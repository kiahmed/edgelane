"""One pull per ticker for Matrix and Torque (app/market_feed.py)."""
import asyncio
import time

import pytest

from app import market_feed as mf
from app.routes import torque as troute
from app.tradier_client import TradierRateLimitError


class Clock:
    t = 1000.0
    def __call__(self):
        return self.t


class Raw:
    base_url = "x"

    def __init__(self):
        self.calls, self.gate, self.fail = [], None, None

    async def _go(self, *c):
        self.calls.append(c)
        if self.gate:
            await self.gate.wait()
        if self.fail:
            raise self.fail

    async def stock_quotes(self, syms):
        await self._go("quotes", *syms)
        return {s: {"symbol": s, "last": 1.0} for s in syms}

    async def option_expirations(self, s):
        await self._go("exp", s)
        return ["2026-12-23"]

    async def options_chain(self, s, e, greeks=True):
        await self._go("chain", s)
        return [{"symbol": f"{s}1", "strike": 1}]

    async def get_orders(self, a):
        return []

    def n(self, kind):
        return sum(c[0] == kind for c in self.calls)


@pytest.fixture
def feed():
    raw, clock = Raw(), Clock()
    f = mf.MarketFeed(raw, clock=clock)
    f.raw, f.clock = raw, clock
    return f


async def _page(f, s="SPX"):
    f.watch(s)
    await f.stock_quote(s)
    e = (await f.option_expirations(s))[0]
    return await f.options_chain(s, e)


async def _matrix(f):
    await f.stock_quotes(["SPX", "SPY"])
    e = (await f.option_expirations("SPX"))[0]
    return await f.options_chain("SPX", e)


async def test_matrix_and_torque_share_one_pull_and_one_clock(feed):
    raw, clock = feed.raw, feed.clock
    await _matrix(feed)                                   # 0 s: Matrix alone
    assert [c[0] for c in raw.calls] == ["quotes", "exp", "chain"] and raw.calls[0] == ("quotes", "SPX", "SPY")
    clock.t += 2
    await _page(feed)                                     # 2 s: Torque joins — same data
    assert len(raw.calls) == 3
    clock.t += 3
    await feed.refresh_due()                              # 5 s: one refresh for both, prices in one call
    assert raw.n("quotes") == 2 and raw.n("chain") == 2 and raw.n("exp") == 1
    clock.t += 1
    await _page(feed); await _matrix(feed)
    assert raw.n("quotes") == 2 and raw.n("chain") == 2


async def test_late_joiner_restarts_the_clock(feed):
    await _matrix(feed)
    feed.clock.t += 9
    await _page(feed)                                     # too old → pulled right then
    assert feed.raw.n("chain") == 2
    feed.clock.t += 4
    await _matrix(feed); await _page(feed)
    assert feed.raw.n("chain") == 2 and feed.raw.n("quotes") == 2


async def test_nobody_asking_means_no_more_pulls(feed):
    await _page(feed)
    feed.clock.t += 1
    await _page(feed)
    feed.clock.t += 4
    await feed.refresh_due()
    n = len(feed.raw.calls)
    for _ in range(10):                                   # the tab closed
        feed.clock.t += 5
        await feed.refresh_due()
    assert len(feed.raw.calls) == n


async def test_matrix_alone_never_keeps_a_ticker_refreshing(feed):
    await _matrix(feed)
    feed.clock.t += 1
    await _matrix(feed)
    feed.clock.t += 6
    await feed.refresh_due()
    assert feed.raw.n("chain") == 1


async def test_second_ticker_adds_one_chain_and_no_extra_price_call(feed):
    await _page(feed, "SPX")
    feed.clock.t += 1
    await _page(feed, "NDX")
    feed.clock.t += 1
    feed.watch("SPX"); feed.watch("NDX")
    feed.raw.calls.clear()
    feed.clock.t += 3                                     # SPX due at 5 s, NDX (4 s) joins it
    await feed.refresh_due()
    assert sorted(c[:2] for c in feed.raw.calls if c[0] == "chain") == [("chain", "NDX"), ("chain", "SPX")]
    q = [c for c in feed.raw.calls if c[0] == "quotes"]
    assert len(q) == 1 and set(q[0][1:]) == {"SPX", "NDX"}


async def test_readers_at_the_same_moment_make_one_pull(feed):
    feed.raw.gate = asyncio.Event()
    ts = [asyncio.ensure_future(_matrix(feed)), *(asyncio.ensure_future(_page(feed)) for _ in range(4))]
    await asyncio.sleep(0.01)
    ts[0].cancel()                                        # one leaves: the others still get their data
    feed.raw.gate.set()
    assert all(await asyncio.gather(*ts[1:]))
    assert feed.raw.n("chain") == 1 and feed.raw.n("quotes") == 1 and feed.raw.n("exp") == 1


async def test_an_order_read_is_fresh_and_never_waits_behind_a_hung_pull(feed):
    await _page(feed)
    feed.clock.t += 3
    await feed.options_chain("SPX", "2026-12-23", max_age=mf.EXECUTION_AGE)
    assert feed.raw.n("chain") == 2                       # 3 s old is fine for the page, not for an order
    feed.clock.t += 6
    feed.raw.gate = asyncio.Event()
    slow = asyncio.ensure_future(_page(feed))
    await asyncio.sleep(0.01)
    hung, feed.raw.gate = feed.raw.gate, None
    feed.clock.t += 3                                     # that pull has been hanging for 3 s
    got = await asyncio.wait_for(feed.stock_quote("SPX", max_age=mf.EXECUTION_AGE), 0.5)
    assert got["last"] == 1.0
    hung.set(); await slow


async def test_failure_raises_and_limit_pauses_display_but_not_orders(feed):
    await _page(feed)
    feed.clock.t += 6
    feed.raw.fail = TradierRateLimitError("429", retry_after_sec=20)
    with pytest.raises(TradierRateLimitError):
        await _page(feed)                                 # never the old copy
    n = len(feed.raw.calls)
    with pytest.raises(TradierRateLimitError):
        await _page(feed)
    await feed.refresh_due()
    assert len(feed.raw.calls) == n                       # paused: no call went out
    feed.raw.fail = None
    assert await feed.stock_quote("SPX", max_age=mf.EXECUTION_AGE)
    feed.clock.t += 25
    assert await _page(feed)


async def test_expirations_are_read_once_a_day(feed):
    day = ["2026-12-23"]
    feed._today = lambda: day[0]
    for _ in range(3):
        await feed.option_expirations("SPX")
    day[0] = "2026-12-24"
    await feed.option_expirations("SPX")
    assert feed.raw.n("exp") == 2


def test_the_feed_never_touches_orders(feed):
    for name in ("place_order", "get_orders", "get_positions", "cancel_order", "_post"):
        with pytest.raises(AttributeError):
            getattr(feed, name)


async def test_background_loop_refreshes_a_watched_ticker():
    raw = Raw()
    f = mf.MarketFeed(raw, refresh=0.3)
    loop = asyncio.ensure_future(f.run())
    try:
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.6:
            await _page(f); await asyncio.sleep(0.05)
        assert 3 <= raw.n("chain") <= 6
    finally:
        loop.cancel()


async def test_an_order_stops_waiting_for_a_joined_pull_that_stalls():
    raw = Raw()
    f = mf.MarketFeed(raw, refresh=0.2)
    await _page(f)
    await asyncio.sleep(0.25)
    raw.gate = asyncio.Event()
    slow = asyncio.ensure_future(_page(f))
    await asyncio.sleep(0.02)
    hung, raw.gate = raw.gate, None                       # the page's pull hangs; a new one would work
    t0 = time.monotonic()
    q, at = await f.read_quote("SPX", max_age=0.15)       # joins it, gives up when it is too old
    assert time.monotonic() - t0 < 0.5 and at >= t0
    hung.set(); await slow


async def test_an_order_tries_for_itself_when_the_joined_pull_fails(feed):
    raw = feed.raw
    raw.gate, raw.fail = asyncio.Event(), RuntimeError("blip")
    page = asyncio.ensure_future(feed.stock_quote("SPX"))
    await asyncio.sleep(0.01)
    order = asyncio.ensure_future(feed.stock_quote("SPX", max_age=mf.EXECUTION_AGE))
    await asyncio.sleep(0.01)
    raw.gate.set(); await asyncio.sleep(0)
    with pytest.raises(RuntimeError):
        await page
    raw.fail = None
    assert (await order)["last"] == 1.0 and raw.n("quotes") == 2


def _chain_client(url="x"):
    from tests.torque.conftest import FakeTradier

    class C(FakeTradier):
        base_url = url
        n, fail = 0, None
        async def stock_quotes(self, syms):
            if self.fail:
                raise self.fail
            return {s: await self.stock_quote(s) for s in syms}
        async def options_chain(self, *a, **k):
            self.n += 1
            return await super().options_chain(*a, **k)
    return C()


@pytest.fixture
def live(monkeypatch):
    house, clock, wall = _chain_client(), Clock(), [time.time()]
    f = mf.MarketFeed(house, clock=clock)
    monkeypatch.setattr(mf, "current", f)
    monkeypatch.setattr(troute.time, "time", lambda: wall[0])
    def go(s):
        clock.t += s; wall[0] += s
    f.house, f.go = house, go
    return f


async def test_get_chain_reads_the_feed_and_keeps_order_reads_fresh(live):
    own = live.house                                      # the app's own key
    await troute._get_chain(own, "NDX", display=True)
    for s, display, pulls in ((3, True, 1), (0, False, 2), (1, False, 2), (3, True, 2), (2, True, 3)):
        live.go(s)
        await troute._get_chain(own, "NDX", display=display)
        assert live.house.n == pulls, (s, display)


async def test_a_connection_to_the_other_tradier_is_priced_from_its_own(live):
    sandbox = _chain_client("https://sandbox")
    await troute._get_chain(live.house, "NDX")
    await troute._get_chain(sandbox, "NDX")               # neither the feed nor its cached copy
    assert sandbox.n == 1 and live.house.n == 1


async def test_a_pages_failed_read_never_blocks_an_order(live):
    from fastapi import HTTPException
    live.house.fail = TradierRateLimitError("429", retry_after_sec=60)
    with pytest.raises(HTTPException):
        await troute._get_chain(live.house, "NDX", display=True)
    live.house.fail = None                                # Tradier is back, the page is still paused
    with pytest.raises(HTTPException):
        await troute._get_chain(live.house, "NDX", display=True)
    assert await troute._get_chain(live.house, "NDX")


async def test_a_refresh_during_a_slow_read_does_not_make_old_data_look_new(live, monkeypatch):
    await troute._get_chain(live.house, "NDX", display=True)
    live.go(4.9); troute._CHAIN_CACHE.clear()
    real = troute._live_spot
    async def slow_spot(*a):
        live.go(1); await live.stock_quote("NDX", 0.5); await live.options_chain("NDX", next(iter(live._exp.values())), max_age=0.5)
        return await real(*a)
    monkeypatch.setattr(troute, "_live_spot", slow_spot)
    await troute._get_chain(live.house, "NDX", display=True)
    stamp = next(iter(troute._CHAIN_CACHE.values()))[0]
    assert troute.time.time() - stamp > 5                 # the data used is 5.9 s old, and says so


def test_limit_expiry_in_milliseconds():
    from app.tradier_client import _retry_after_from_headers as ra
    t = time.time() + 3
    assert 1 < ra({"X-Ratelimit-Expiry": str(int(t * 1000))}) < 4
    assert 1 < ra({"X-Ratelimit-Expiry": str(int(t))}) < 4


@pytest.mark.parametrize("trouble", ["hangs", "limit"])
async def test_a_users_own_orders_never_depend_on_the_app_key(live, trouble):
    user = _chain_client()                                # same Tradier, the user's own key
    if trouble == "limit":
        live.house.fail = TradierRateLimitError("429", retry_after_sec=60)
        with pytest.raises(Exception):
            await troute._get_chain(live.house, "NDX", display=True)
    else:
        async def hang(*a, **k):
            await asyncio.sleep(30)
        live.house.stock_quotes = live.house.options_chain = live.house.option_expirations = hang
        page = asyncio.ensure_future(troute._get_chain(live.house, "NDX", display=True))
        await asyncio.sleep(0.01)
    try:
        assert await asyncio.wait_for(troute._get_chain(user, "NDX"), 1.0)
        assert user.n == 1
    finally:
        if trouble == "hangs":
            page.cancel()


async def test_a_users_order_borrows_a_fresh_copy_but_not_an_old_one(live):
    user = _chain_client()
    await troute._get_chain(live.house, "NDX", display=True)
    troute._CHAIN_CACHE.clear(); live.go(1)
    await troute._get_chain(user, "NDX")
    assert user.n == 0
    assert troute.time.time() - next(iter(troute._CHAIN_CACHE.values()))[0] == pytest.approx(1, abs=0.01)
    troute._CHAIN_CACHE.clear(); live.go(2)
    await troute._get_chain(user, "NDX")
    assert user.n == 1


async def test_an_order_asks_for_its_own_symbol_alone(feed):
    await feed.stock_quotes(["SPX", "BADSYM"])
    feed.clock.t += 3
    await feed.stock_quote("SPX", max_age=mf.EXECUTION_AGE)
    assert feed.raw.calls[-1] == ("quotes", "SPX")


async def test_an_order_does_not_join_a_pull_that_is_already_slow(feed):
    feed.raw.gate = asyncio.Event()
    page = asyncio.ensure_future(feed.stock_quote("SPX"))
    await asyncio.sleep(0.01)
    hung, feed.raw.gate = feed.raw.gate, None
    feed.clock.t += 0.6
    assert await asyncio.wait_for(feed.stock_quote("SPX", max_age=mf.EXECUTION_AGE), 0.2)
    hung.set(); await page


async def test_matrix_stamps_when_its_data_was_pulled(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from app import poller
    async def poll(*a, **k):
        return {"spot": 1.0, "_data_age": 4.0}
    monkeypatch.setattr(poller, "poll_symbol", poll)
    monkeypatch.setattr(poller, "state", poller.PollerState())
    await poller._poll_all(["SPX"], None, None, SimpleNamespace())
    at = datetime.fromisoformat(poller.state.last_poll_at["SPX"].replace("Z", "+00:00"))
    assert 3.5 < (datetime.now(timezone.utc) - at).total_seconds() < 6
    assert "_data_age" not in poller.state.latest_by_symbol["SPX"]


async def test_matrix_measures_the_age_of_a_shared_copy(monkeypatch):
    from types import SimpleNamespace
    from app import poller
    from app.mock_tradier import MockTradierClient
    clock = Clock()
    f = mf.MarketFeed(MockTradierClient(), clock=clock)
    monkeypatch.setattr(poller, "state", poller.PollerState())
    s = SimpleNamespace(level_feed_enabled=False)
    await poller.poll_symbol("SPX", f, None, s, persist=False)
    clock.t += 4
    out = await poller.poll_symbol("SPX", f, None, s, persist=False)
    assert out["_data_age"] == pytest.approx(4.0)
