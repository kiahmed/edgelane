"""The listeners on the Simmer backend's shared quote watcher (owner, 2026-12-23): no
token of their own, freshness and urgency passed per read, a held read = skipped."""
from __future__ import annotations

import contextlib

import pytest

from app.path_a.listen import budget as B


class Held(Exception):
    skipped = True


class Watcher:
    is_quote_watcher = True
    base_url = "https://x"

    def __init__(self):
        self.reads: list[tuple[str, dict]] = []
        self.hold = False
        self._how: dict = {}

    @contextlib.contextmanager
    def reading(self, **how):
        self._how = how
        try:
            yield
        finally:
            self._how = {}

    async def stock_quote(self, sym):
        if self.hold:
            raise Held()
        self.reads.append((sym, dict(self._how)))
        return {"symbol": sym}

    def health(self):
        return {"calls": {"by_kind": {"quote": 3}}, "tickers": 9}


class Raw:
    async def stock_quote(self, sym):
        return {"symbol": sym}


async def test_reads_carry_freshness_and_urgency():
    w = Watcher()
    c, budget = B.wrap_client(w, lambda: 45.0)
    assert isinstance(c, B.WatcherClient) and c.base_url == "https://x"
    await c.stock_quote("MU")                                   # a routine read
    with B.priority("confirm"), B.fresh(B.CONFIRM_MAX_AGE_S):
        await c.stock_quote("MU")
    with B.priority("trade"), B.fresh(B.TRADE_MAX_AGE_S):
        await c.stock_quote("MU")
    with B.priority("baseline"), B.at_most(B.SNAP_MAX_AGE_S):
        await c.stock_quote("MU")
    with B.priority("flow"):
        await c.stock_quote("MU")
    with B.fresh(B.NOW):
        await c.stock_quote("MU")
    assert [h for _, h in w.reads] == [
        {"priority": "normal"}, {"priority": "confirm", "max_age": 30.0},
        {"priority": "trade", "max_age": 8.0}, {"priority": "background", "max_age": 10.0},
        {"priority": "background"}, {"priority": "normal", "max_age": 0.0}]
    # routine reads are never "confirm": that priority does not wait for the budget
    assert B.WATCHER_PRIORITY["core"] == "normal"


async def test_a_held_read_is_skipped_and_counts_as_starved():
    w = Watcher()
    c, budget = B.wrap_client(w, lambda: 45.0)
    w.hold = True
    with B.priority("baseline"):
        with pytest.raises(B.BudgetSkipped):
            await c.stock_quote("MU")
    h = budget.health()
    assert h["shared"] is True and h["options_starved"] is True
    assert h["skipped_15m"] == {"baseline": 1, "flow": 0} and h["tickers"] == 9

    class Real(Exception):                                      # Tradier's own limit answer
        pass

    async def boom(sym):
        raise Real("429")
    w.stock_quote = boom
    with pytest.raises(Real):
        await c.stock_quote("MU")


async def test_a_raw_client_keeps_the_listeners_own_bucket():
    c, budget = B.wrap_client(Raw(), lambda: 45.0)
    assert isinstance(c, B.BudgetedClient) and isinstance(budget, B.TradierBudget)
    with B.priority("trade"), B.fresh(B.TRADE_MAX_AGE_S):       # unknown to the bucket: core
        assert await c.stock_quote("MU") == {"symbol": "MU"}
    assert budget.health()["per_min"] == 45.0


def test_quota_violation_is_a_limit_answer():
    assert B._is_rate_limit(RuntimeError('HTTP 400: "Quota Violation"')) == 0.0
    assert B._is_rate_limit(RuntimeError("HTTP 429")) == 0.0
    assert B._is_rate_limit(RuntimeError("HTTP 500")) is None


# ----------------------------------------------- review 2026-12-23 (2 HIGH, 2 MED) ----

def test_at_most_never_loosens_what_the_caller_asked():
    with B.at_most(10):
        assert B.MAX_AGE.get() == 10.0
    with B.fresh(8), B.at_most(10):
        assert B.MAX_AGE.get() == 8.0
    with B.fresh(30), B.at_most(10):
        assert B.MAX_AGE.get() == 10.0
    assert B.MAX_AGE.get() is None


def test_routine_bars_must_be_read_after_the_last_minute_ended():
    """MED 2: a copy read at 10:00:20 holds the 10:00 bar half-formed; reused at
    10:01:10 it would be checked as finished."""
    from datetime import datetime, timezone
    from app.path_a.listen.listeners.tape import bars_max_age
    at = lambda s, us=0: datetime(2026, 12, 23, 15, 1, s, us, tzinfo=timezone.utc)  # noqa: E731
    assert bars_max_age(at(10)) == 10.0               # only data read since 10:01:00
    assert bars_max_age(at(0)) == 1.0 and bars_max_age(at(59, 500000)) == 55.0


async def test_bookings_keep_their_lock_and_never_raise():
    """HIGH 1: book() lost its lock and its handler — six tickers at once went past
    the limit of 3 open, and a failing option read raised out of book()."""
    import asyncio
    from tests.path_a.listen import test_paper_stage2 as T

    class SlowOpts(T.Opts):
        async def snapshot(self, ticker):
            await asyncio.sleep(0)                    # lets the other bookings in
            return self.snap
    tr, book, _, _ = T.trader(users=("u1",))
    tr.d.options.__class__ = SlowOpts
    res = await asyncio.gather(*[tr.book(t, "up", confidence=0.9, tier="strong")
                                 for t in ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")])
    assert sum(r["booked"] for r in res) == 3 == len(book.opened)
    assert sum(1 for r in res if "limit" in str(r.get("reason"))) == 3

    class Broken(T.Opts):
        async def snapshot(self, ticker):
            raise RuntimeError("chain read failed")
    tr2, book2, _, _ = T.trader(users=("u1",))
    tr2.d.options.__class__ = Broken
    r = await tr2.book("NVDA", "up", confidence=0.9, tier="strong")
    assert r == {"booked": 0, "reason": "booking failed (RuntimeError)"} and not book2.opened


async def test_a_slow_read_on_one_ticker_does_not_hold_up_another():
    """MED 1: one lock for every ticker made a booking wait behind a slow baseline."""
    import asyncio
    from tests.path_a.listen.test_market import Client, Clock, T0
    from app.path_a.listen.market import OptionsWatch
    gate = asyncio.Event()

    class Slow(Client):
        async def options_chain(self, sym, exp, greeks=True):
            if sym == "SLOW":
                await gate.wait()
            return await super().options_chain(sym, exp, greeks)

        async def stock_quotes(self, syms):
            return {s: {"last": 101.0} for s in syms}
    clock = Clock(T0)
    w = OptionsWatch(Slow(), clock=clock, sleep=clock.sleep)
    slow = asyncio.create_task(w.snapshot("SLOW"))
    await asyncio.sleep(0)
    got = await asyncio.wait_for(w.snapshot("TSLA"), 1.0)      # not behind SLOW
    assert got is not None and not slow.done()
    gate.set()
    assert await slow is not None


async def test_a_booking_never_uses_an_old_chain_stamped_as_new():
    """HIGH 2, with the real watcher, options watch and trader together: a chain the
    watcher read minutes ago must not become a snapshot "taken now", and a booking
    reads its own prices."""
    from dataclasses import replace
    from app.simmer_quotes import QuoteWatcher
    from app.path_a.listen.market import OptionsWatch
    from tests.path_a.listen import test_paper_stage2 as T

    t = [0.0]
    start = T.et(2026, 12, 22, 10, 30)
    from datetime import timedelta
    now = lambda: start + timedelta(seconds=t[0])                # noqa: E731
    ask = {"v": 2.10}
    chain_reads = []

    class Tradier:
        async def stock_quotes(self, syms):
            return {s: {"symbol": s, "last": 100.0} for s in syms}

        async def stock_quote(self, sym):
            return {"symbol": sym, "last": 100.0}

        async def option_expirations(self, sym):
            return [T.EXP]

        async def options_chain(self, sym, exp, greeks=True):
            chain_reads.append(t[0])
            stamp = int(now().timestamp() * 1000)
            return [{"option_type": k, "strike": st, "bid": round(ask["v"] - 0.10, 2),
                     "ask": ask["v"], "volume": 50, "open_interest": 300,
                     "symbol": f"NVDA{k[0].upper()}{st}", "bid_date": stamp, "ask_date": stamp}
                    for k in ("call", "put") for st in (98, 99, 100, 101, 102)]

        async def quotes(self, symbols, greeks=False):
            return []

    async def no_sleep(_s):
        return None
    watcher = QuoteWatcher(Tradier(), clock=lambda: t[0], sleep=no_sleep, now=now)
    client, _ = B.wrap_client(watcher, lambda: 45.0)
    assert isinstance(client, B.WatcherClient)
    ow = OptionsWatch(client, clock=now, sleep=no_sleep, monotonic=lambda: t[0],
                      is_regular=lambda at: True)
    with B.priority("flow"):
        first = await ow.snapshot_shared("NVDA")                 # the flow ear, at 0 s
    assert first is not None and first.calls[0].ask == 2.10
    t[0], ask["v"] = 170.0, 3.50
    with B.priority("baseline"):
        base = await ow.snapshot("NVDA")                         # a baseline, at 170 s
    assert base.calls[0].ask == 3.50 and chain_reads[-1] == 170.0     # read then, not reused
    t[0], ask["v"] = 195.0, 4.05
    tr, book, _, clock = T.trader(users=("u1",), clock=T.Clock(now()),
                                  settings=replace(T.S, paper_max_spread_pct=50))
    tr.d = replace(tr.d, options=ow, client=client)
    res = await tr.book("NVDA", "up", confidence=0.9, tier="strong")
    assert res["booked"] == 1, res
    assert chain_reads[-1] == 195.0                              # its own read
    assert book.opened[0][2]["entry_price"] == 4.05 if "entry_price" in book.opened[0][2] \
        else res["contract"]["ask"] == 4.05
