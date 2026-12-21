"""A provider with no data (pre-open Yahoo, a blip) is a quiet skip, not an error."""
import logging

import pytest

from app import simmer_watcher as w


class _NoChain:
    provider_name = "fake"

    async def daily_bars(self, *a, **k):
        return []

    async def quote(self, symbol):
        return {"last": 100.0}

    async def expirations(self, symbol):
        return ["2026-12-24", "2027-01-15"]

    async def chain(self, symbol, exp):
        return []


class _NoSpot(_NoChain):
    async def quote(self, symbol):
        return {}


def test_data_gap_is_still_a_runtime_error():
    assert issubclass(w.DataGap, RuntimeError)


@pytest.mark.parametrize("provider, text", [(_NoChain(), "empty chain"), (_NoSpot(), "no spot price")])
async def test_analyze_symbol_raises_data_gap(provider, text):
    with pytest.raises(w.DataGap, match=text):
        await w.analyze_symbol(provider, None, "MSTR", research={}, regime={})


def test_all_gaps_in_regular_session_alarms_once_a_day(caplog):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    w._all_gap_days.clear()
    early = datetime(2026, 12, 21, 9, 20, tzinfo=et)
    later = datetime(2026, 12, 21, 10, 0, tzinfo=et)
    assert not w._all_gaps_check(5, 5, True, early)        # pre-open window: quiet
    assert not w._all_gaps_check(4, 5, True, later)        # some tickers fine: quiet
    assert not w._all_gaps_check(5, 5, False, later)       # market closed: quiet
    with caplog.at_level(logging.ERROR):
        assert w._all_gaps_check(5, 5, True, later)        # every ticker empty: alarm
    assert "no data for all 5" in caplog.text
    assert "no data for all 5" in w.state.last_error
    assert not w._all_gaps_check(5, 5, True, later)        # once per day
