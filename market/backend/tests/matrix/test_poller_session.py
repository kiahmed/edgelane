"""Matrix polls only in the regular session (owner, 2026-12-20): 09:30–16:00 ET
on trading days, the real close on a half day, nothing on holidays or
weekends — the window from Tradier's market calendar. Outside it nothing is
fetched; the UI keeps the last session's snapshot (saved to disk)."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app import poller

ET = ZoneInfo("America/New_York")


def _cal(day: str, status="open", start="09:30", end="16:00"):
    d = {"date": day, "status": status}
    if status == "open":
        d["open"] = {"start": start, "end": end}
    return {"calendar": {"days": {"day": [{"date": "2026-12-01", "status": "open",
                                           "open": {"start": "09:30", "end": "16:00"}}, d]}}}


class Cal:
    def __init__(self, resp=None, boom=False):
        self.resp, self.boom, self.calls = resp, boom, 0

    async def market_calendar(self, month, year):
        self.calls += 1
        if self.boom:
            raise RuntimeError("timeout")
        return self.resp


@pytest.fixture(autouse=True)
def _clean():
    poller._sessions.clear()
    poller._session_retry_at.clear()
    _reset()
    yield
    poller._sessions.clear()
    poller._session_retry_at.clear()
    _reset()


def _reset():
    poller.state.latest_by_symbol.clear()
    poller.state.last_poll_at.clear()
    poller.state.latest_contracts_by_symbol.clear()
    poller.state.latest_quote_by_symbol.clear()
    poller.state.latest_spy_spot = None


async def test_regular_day_session():
    c = Cal(_cal("2026-12-21"))
    assert await poller.matrix_session(c, date(2026, 12, 21)) == (time(9, 30), time(16, 0))
    await poller.matrix_session(c, date(2026, 12, 21))
    assert c.calls == 1                                   # once per day


async def test_half_day_closes_early():
    c = Cal(_cal("2026-11-27", end="13:00"))
    s = await poller.matrix_session(c, date(2026, 11, 27))
    assert s == (time(9, 30), time(13, 0))
    assert poller.matrix_market_state(s, datetime(2026, 11, 27, 12, 59, tzinfo=ET)) == (True, "open")
    open_, why = poller.matrix_market_state(s, datetime(2026, 11, 27, 13, 0, tzinfo=ET))
    assert not open_ and "early close 13:00" in why


async def test_holiday_is_closed_all_day():
    c = Cal(_cal("2026-12-25", status="closed"))
    s = await poller.matrix_session(c, date(2026, 12, 25))
    assert s is None
    assert poller.matrix_market_state(s, datetime(2026, 12, 25, 11, 0, tzinfo=ET)) == (False, "holiday")


async def test_weekend_never_calls_tradier():
    c = Cal(_cal("2026-12-20"))
    assert await poller.matrix_session(c, date(2026, 12, 20)) is None
    assert c.calls == 0
    open_, why = poller.matrix_market_state(None, datetime(2026, 12, 20, 12, 0, tzinfo=ET))
    assert not open_ and why.startswith("weekend")


async def test_calendar_failure_falls_back_and_retries_later():
    c = Cal(boom=True)
    assert await poller.matrix_session(c, date(2026, 12, 21)) == poller._FALLBACK_SESSION
    await poller.matrix_session(c, date(2026, 12, 21))
    assert c.calls == 1                                   # throttled, not every loop


@pytest.mark.parametrize("hm,open_", [((9, 29), False), ((9, 30), True), ((15, 59), True),
                                      ((16, 0), False), ((20, 0), False), ((4, 0), False)])
def test_regular_window_edges(hm, open_):
    now = datetime(2026, 12, 21, *hm, tzinfo=ET)
    assert poller.matrix_market_state(poller._FALLBACK_SESSION, now)[0] is open_


def test_last_snapshot_round_trip(tmp_path):
    s = SimpleNamespace(db_path_expanded=tmp_path / "market.duckdb")
    poller.state.latest_by_symbol["SPX"] = {"spot": 6900.5, "ts": "2026-12-18T21:00:00Z"}
    poller.state.last_poll_at["SPX"] = "2026-12-18T20:59:50Z"
    poller.state.latest_contracts_by_symbol["SPX"] = [{"strike": 6900, "side": "call"}]
    poller.state.latest_quote_by_symbol["SPX"] = {"last": 6900.5, "prevclose": 6880.0}
    poller.state.latest_spy_spot = 688.1
    poller.save_last_snapshots(s)
    _reset()
    assert poller.load_last_snapshots(s) == 1
    assert poller.state.latest_by_symbol["SPX"]["spot"] == 6900.5
    assert poller.state.last_poll_at["SPX"] == "2026-12-18T20:59:50Z"
    # the level feed still serves the last session off-hours (admin prior-close check)
    from app.routes.internal_feed import build_feed
    poller.state.market_open = False
    f = build_feed("SPX")
    assert f is not None and f["spx_prevclose"] == 6880.0 and f["spy_spot"] == 688.1


async def test_closed_loop_fetches_nothing_and_seeds_the_ui(monkeypatch, tmp_path):
    """Live backend outside the session: no _poll_all call; the saved snapshot loads."""
    s = SimpleNamespace(db_path_expanded=tmp_path / "market.duckdb", symbols=["SPX"],
                        poll_interval_sec=20, market_hours_tz="America/New_York",
                        should_poll_when_market_closed=False, display_when_closed=True,
                        tradier_mode="production")
    poller.state.latest_by_symbol["SPX"] = {"spot": 1.0}
    poller.save_last_snapshots(s)
    poller.state.latest_by_symbol.clear()
    polled = []

    async def _poll_all(*a, **k):
        polled.append(1)

    sleeps = []

    async def _sleep(sec):
        sleeps.append(sec)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(poller, "_poll_all", _poll_all)
    monkeypatch.setattr(poller, "matrix_market_state", lambda *a, **k: (False, "weekend (Sunday)"))
    monkeypatch.setattr(poller.asyncio, "sleep", _sleep)
    with pytest.raises(asyncio.CancelledError):
        await poller.poll_loop(Cal(boom=True), None, s)
    assert polled == []
    assert poller.state.latest_by_symbol["SPX"] == {"spot": 1.0}
    assert poller.state.market_reason == "weekend (Sunday)"


async def test_closed_boot_with_nothing_saved_reads_once(monkeypatch, tmp_path):
    """No saved snapshot (first boot / new volume): exactly ONE display-only
    read per boot, persist=False, then saved; never again while closed."""
    s = SimpleNamespace(db_path_expanded=tmp_path / "market.duckdb", symbols=["SPX"],
                        poll_interval_sec=20, market_hours_tz="America/New_York",
                        should_poll_when_market_closed=False, display_when_closed=True,
                        tradier_mode="production")
    calls = []

    async def _poll_all(symbols, tc, db, settings, persist=True):
        calls.append(persist)
        poller.state.latest_by_symbol["SPX"] = {"spot": 2.0}

    sleeps = []

    async def _sleep(sec):
        sleeps.append(sec)
        if len(sleeps) >= 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(poller, "_poll_all", _poll_all)
    monkeypatch.setattr(poller, "matrix_market_state", lambda *a, **k: (False, "weekend (Sunday)"))
    monkeypatch.setattr(poller.asyncio, "sleep", _sleep)
    with pytest.raises(asyncio.CancelledError):
        await poller.poll_loop(Cal(boom=True), None, s)
    assert calls == [False]
    assert (tmp_path / "matrix_last_snapshot.json").exists()


def test_snapshot_path_with_the_real_settings_view(monkeypatch, tmp_path):
    """poll_loop gets main._settings_view, which has no db_path_expanded: the
    path must come from the process settings, not silently be None."""
    from app import main
    view = main._settings_view(SimpleNamespace(
        symbols=["SPX"], poll_interval_sec=20, market_hours_tz="America/New_York",
        market_open="09:30", market_close="16:00", width_preferences=[], tradier_env="x",
        level_feed_enabled=True), False, "production")
    monkeypatch.setattr("app.config.get_settings",
                        lambda: SimpleNamespace(db_path_expanded=tmp_path / "market.duckdb"))
    assert poller._last_snapshot_path(view) == tmp_path / "matrix_last_snapshot.json"
