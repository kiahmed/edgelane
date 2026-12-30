"""Everything Path B and the shared watcher do by the clock follows Tradier's calendar."""
import asyncio
from datetime import date, datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app import market_session, simmer_hours as hours, simmer_overnight as ov, simmer_paper as paper
from app import simmer_quotes as sq, simmer_watcher as sw
from app.tradier_client import TradierError

ET = ZoneInfo("America/New_York")
WED, HALF, HOLIDAY, SAT, MON = (date(2026, 12, d) for d in (23, 24, 25, 26, 28))


async def _gives(out):
    return out


def at(day, h, m=0, s=0):
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=ET)


class Calendar:
    """Tradier's calendar around Christmas 2026, and a count of every other read."""

    def __init__(self, fail=False):
        self.fail, self.reads, self.market = fail, 0, []

    async def market_calendar(self, month, year):
        self.reads += 1
        if self.fail:
            raise TradierError("down")
        days = []
        for d in range(1, 32):
            day = date(year, month, d)
            shut = day.weekday() >= 5 or (month, d) in ((12, 25), (1, 1))
            days.append({"date": day.isoformat(), "status": "closed" if shut else "open",
                         **({} if shut else {"open": {
                             "start": "09:30", "end": "13:00" if (month, d) == (12, 24) else "16:00"}})})
        return {"calendar": {"days": {"day": days}}}

    def __getattr__(self, name):
        if name not in ("_get", "options_chain", "option_expirations", "stock_quote", "stock_quotes"):
            raise AttributeError(name)

        async def read(*a, **k):
            self.market.append(name)
            return [] if name != "stock_quotes" else {}
        return read


@pytest.fixture
async def cal():
    c = Calendar()
    assert await hours.load(c, at(HOLIDAY, 8))
    return c


async def test_a_few_reads_cover_the_days_around_today(cal):
    w = sq.QuoteWatcher(Calendar())
    market_session._sessions.clear(); hours._ahead.clear()
    assert await hours.load(w, at(HOLIDAY, 8)) and w._raw.reads == 2          # December and January
    assert await hours.load(w, at(HOLIDAY, 8)) and w._raw.reads == 2          # then nothing


@pytest.mark.parametrize("when,open_", [
    (at(WED, 9, 29), False), (at(WED, 9, 30), True), (at(WED, 15, 59), True), (at(WED, 16), False),
    (at(HALF, 9, 30), True), (at(HALF, 12, 59), True), (at(HALF, 13), False), (at(HALF, 15), False),
    (at(HOLIDAY, 11), False), (at(SAT, 11), False), (at(MON, 11), True)])
async def test_open_only_in_the_real_session(cal, when, open_):
    assert hours.status(when)[0] is open_


async def test_every_schedule_follows_the_calendar(cal):
    on = lambda now: (sw._should_import(now, False), sw._should_catalyst(now, True, False),  # noqa: E731
                      sw._opening_window(now))
    assert on(at(WED, 10)) == on(at(HALF, 10)) == (True, True, True)
    assert on(at(WED, 15)) == (True, True, False)
    assert on(at(HALF, 13)) == on(at(HOLIDAY, 7)) == on(at(HOLIDAY, 10)) == on(at(SAT, 10)) == (False,) * 3
    assert sw._overnight_sleep(at(HOLIDAY, 8), False) == 600.0                # no 5-minute board reads
    assert sw._overnight_sleep(at(HALF, 8), False) == 300.0
    assert sw._overnight_sleep(at(HALF, 12, 50), True) == 60.0


async def test_the_closing_reading_is_taken_just_before_the_real_close(cal):
    due = lambda now: sw._captures_due(now, open_=hours.status(now)[0], readings_done={"10:00"})  # noqa: E731
    assert due(at(HALF, 12, 58)) == due(at(WED, 15, 58)) == ["16:00"]
    assert due(at(HALF, 12, 54)) == due(at(HALF, 13)) == due(at(HALF, 15, 58)) == due(at(HOLIDAY, 15, 58)) == []


async def test_the_days_iv_row_and_the_last_sweep(cal):
    assert [sw._is_capture_window(now=t) for t in (at(HALF, 12, 49), at(HALF, 12, 51), at(HALF, 13),
                                                   at(WED, 15, 51), at(HOLIDAY, 12, 51), at(SAT, 12))] \
        == [False, True, False, True, False, False]
    assert sw._open_sleep(300, at(HALF, 11)) == 300
    assert sw._open_sleep(900, at(HALF, 12, 45)) == 301                       # wakes in the window
    assert sw._open_sleep(300, at(HALF, 12, 51)) == 60                        # again until it is written
    assert sw._open_sleep(300, at(HALF, 12, 57, 30)) == 151                   # none starts near the close
    assert sw._open_sleep(300, at(HALF, 13)) == 1.0


async def test_the_next_open_skips_the_holiday_and_the_weekend(cal):
    assert hours.seconds_until_open(at(HALF, 13)) == 3 * 86400 + 20.5 * 3600
    assert hours.seconds_until_open(at(MON, 9)) == 1800


@pytest.mark.parametrize("when,day", [
    (at(HALF, 14), HALF), (at(HOLIDAY, 6), HALF), (at(HOLIDAY, 9), HALF), (at(SAT, 9), HALF),
    (at(MON, 6), HALF), (at(MON, 7), MON)])
async def test_the_last_board_stays_up_over_a_holiday(cal, when, day):
    assert ov.display_session(when) == day.isoformat()


async def test_paper_and_live_use_the_same_close(cal):
    p = SimpleNamespace(_tradier=cal)
    assert [await paper.session_close(p, d.isoformat()) for d in (WED, HALF, HOLIDAY)] \
        == [(16, 0), (13, 0), (0, 0)]


async def test_an_unreadable_calendar_means_a_normal_weekday():
    c = Calendar(fail=True)
    for _ in range(5):
        assert await hours.load(c, at(HALF, 10)) is False
    assert c.reads == 1                                                       # asked again in 10 minutes
    assert hours.session(HALF) == (time(9, 30), time(16)) and hours.session(SAT) is None
    c.fail = False
    market_session._session_retry_at.clear()
    assert await hours.load(c, at(HALF, 10)) and hours.session(HALF)[1] == time(13)


@pytest.mark.parametrize("when,refreshed", [
    (at(WED, 11), 2), (at(WED, 17), 0), (at(HALF, 12, 59), 2), (at(HALF, 13), 0), (at(HOLIDAY, 11), 0),
    (at(WED, 8), 1)])
async def test_the_shared_watcher_refreshes_nothing_outside_the_session(cal, when, refreshed):
    clock = [1000.0]
    w = sq.QuoteWatcher(cal, clock=lambda: clock[0], now=lambda: when)
    w.tickers = ["MU"]

    async def fetch():
        return {}
    with w.reading(max_age=175):
        await w._read(("bars", "MU"), "bars", fetch)
        await w._read(("chain", "MU", "2026-12-31"), "chain", fetch)
    clock[0] += 181
    assert await w.refresh_wanted() == refreshed


async def test_a_closed_sweep_reads_no_market_data(cal, fresh_db, monkeypatch):
    async def pairs():
        return [("NVDA", None), ("MU", "2027-01-15")]

    async def none(*a, **k):
        return None
    monkeypatch.setattr(sw, "watchlist_union", pairs)
    monkeypatch.setattr(sw, "_refresh_news", lambda *a: asyncio.sleep(0, {}))
    monkeypatch.setattr(sw.supabase_admin, "rq_symbols_active", lambda: asyncio.sleep(0, set()))
    sw.state.market_open = False
    assert await sw.sweep(cal, fresh_db) == {} and cal.market == []


@pytest.mark.parametrize("when,calls", [(at(HOLIDAY, 7, 5), []), (at(HALF, 13, 1), []), (at(HALF, 15, 58), []),
                                        (at(SAT, 10), []), (at(HALF, 7, 5), ["import"]),
                                        (at(HALF, 11), ["analysis", "trades"])])
async def test_the_overnight_loop_does_nothing_on_a_closed_market(cal, monkeypatch, when, calls):
    did = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return when.astimezone(tz) if tz else when

    def note(name, out=1):
        async def f(*a, **k):
            did.append(name)
            return out
        return f

    def gives(out):
        async def f(*a, **k):
            return out
        return f

    async def stop(*a):
        raise asyncio.CancelledError
    monkeypatch.setattr(sw, "datetime", Clock)
    monkeypatch.setattr(hours, "datetime", Clock)
    monkeypatch.setattr(sw.simmer_config, "setup_loaded", lambda: True)
    monkeypatch.setattr(sw.simmer_config, "overnight_llm", lambda: {"enabled": False})
    monkeypatch.setattr(sw.supabase_admin, "list_simmer_overnight", gives([{"symbol": "MU"}]))
    monkeypatch.setattr(sw.catalyst, "run_catalyst", gives({}))
    monkeypatch.setattr(sw.direction, "tick", gives(None))
    monkeypatch.setattr(sw, "overnight_alert_fanout", gives(0))
    monkeypatch.setattr(ov, "run_import", note("import", {}))
    monkeypatch.setattr(ov, "refresh_analysis", note("analysis", 0))
    monkeypatch.setattr(sw, "_trade_pass", note("trades"))
    monkeypatch.setattr(sw.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await sw.overnight_loop(SimpleNamespace(_tradier=cal), "America/New_York")
    assert did == calls and cal.market == []


async def test_todays_bar_comes_from_the_quote_when_history_lacks_it(fresh_db, monkeypatch):
    today = datetime.now(ET).date().isoformat()

    class P:
        async def daily_bars(self, s, n):
            return [{"date": "2026-01-05", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5}]

        async def quote(self, s):
            return {"open": 10.0, "high": 12.0, "low": 9.0, "last": 11.0}
    monkeypatch.setattr(sw, "_is_capture_window", lambda *a, **k: True)
    assert await sw.record_iv_history(fresh_db, {"k": {"symbol": "MU", "spot": 11.0}}, P()) == 1
    row = fresh_db.fetch_simmer_iv_history("MU", 5)[-1]
    assert str(row["session_date"])[:10] == today and (row["open_px"], row["close_px"]) == (10.0, 11.0)


async def test_a_late_change_to_the_calendar_counts_on_the_day():
    assert await hours.load(Calendar(), at(date(2026, 12, 18), 10)) and hours.session(WED)[1] == time(16)
    fresh = Calendar()

    async def closed(month, year):
        fresh.reads += 1
        return {"calendar": {"days": {"day": [{"date": WED.isoformat(), "status": "closed"}]}}}
    fresh.market_calendar = closed
    await hours.load(fresh, at(WED, 0, 5))
    assert hours.session(WED) is None
    hours._ahead.update({f"2026-12-{d}": (time(9, 30), time(16)) for d in (28, 29, 30)})
    reads = fresh.reads
    await hours.load(fresh, at(WED, 9))
    assert fresh.reads == reads                                               # once, on the day


@pytest.mark.parametrize("day,close", [(HALF, time(13)), (HOLIDAY, None)])
async def test_a_day_read_ahead_stands_while_it_is_read_again(cal, day, close):
    during = []

    async def slow(month, year):
        during.append(hours.session(day))
        raise TradierError("down")
    market_session._sessions.clear()                                                  # a new day: read again
    assert await hours.load(cal, at(WED, 10))
    cal.market_calendar = slow
    await hours.load(cal, at(day, 10))
    for s in (*during, hours.session(day)):
        assert (s and s[1]) == close
    assert len(during) == 1


async def test_the_iv_day_is_done_only_when_every_ticker_has_its_row(fresh_db, monkeypatch):
    today, quote_ok = datetime.now(ET).date().isoformat(), []

    class P:
        async def daily_bars(self, s, n):
            return [{"date": "2026-01-05", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5}]

        async def quote(self, s):
            return {"open": 10.0, "high": 12.0, "low": 9.0, "last": 11.0} if quote_ok else {}
    monkeypatch.setattr(sw, "_is_capture_window", lambda *a, **k: True)
    mu, arm = {"symbol": "MU", "spot": 11.0}, {"symbol": "ARM", "spot": 5.0}
    await sw.record_iv_history(fresh_db, {"a": mu}, P(), ["ARM", "MU"])
    row = fresh_db.fetch_simmer_iv_history("MU", 5)[-1]
    assert (row["open_px"], row["close_px"]) == (None, 11.0)                  # never yesterday's bar
    assert sw.state.last_iv_history_date is None
    quote_ok.append(1)
    await sw.record_iv_history(fresh_db, {"a": mu}, P(), ["ARM", "MU"])
    assert fresh_db.fetch_simmer_iv_history("MU", 5)[-1]["open_px"] == 10.0
    assert sw.state.last_iv_history_date is None                              # ARM is missing
    assert await sw.record_iv_history(fresh_db, {"a": mu, "b": arm}, P(), ["ARM", "MU"]) == 1
    assert sw.state.last_iv_history_date == today


async def test_an_expired_pin_keeps_its_news_and_card_while_closed(cal, fresh_db, monkeypatch):
    news = []

    async def pairs():
        return [("MU", "2026-01-02")]

    async def research(db, sym, provider=None, market_data=True):
        news.append((sym, market_data))
        return {"symbol": sym}

    async def none():
        return set()
    now = datetime.now(ET).isoformat()
    monkeypatch.setattr(sw, "watchlist_union", pairs)
    monkeypatch.setattr(sw, "load_research", research)
    monkeypatch.setattr(sw.supabase_admin, "rq_symbols_active", none)
    sw.state.latest_by_key["MU|2026-01-02"] = {"symbol": "MU", "expiration": "2026-01-02", "computed_at": now}
    sw.state.market_open = False
    assert await sw.sweep(cal, fresh_db) == {}                                # nothing to publish
    assert news == [("MU", False)] and "MU|2026-01-02" in sw.state.latest_by_key and cal.market == []


async def test_an_on_demand_analysis_never_runs_without_the_market_guard(monkeypatch):
    calls = []

    async def compute(p):
        calls.append(p)
        return {"state": "stressed"}
    monkeypatch.setattr(sw, "compute_regime", compute)
    failed = {"state": "calm", "data_quality": [sw.NO_TERM_STRUCTURE]}
    monkeypatch.setattr(sw, "compute_regime", lambda p: _gives(failed))
    assert await sw.regime_now("p") == failed and sw.state.regime is None     # not kept
    monkeypatch.setattr(sw, "compute_regime", compute)
    assert await sw.regime_now("p") == await sw.regime_now("p") == {"state": "stressed"} and calls == ["p"]


async def test_a_client_without_a_calendar_never_holds_up_the_one_that_has_it(cal):
    market_session._sessions.clear(); hours._ahead.clear()
    assert not await hours.load(None, at(HALF, 10))
    assert await hours.load(cal, at(HALF, 10)) and hours.session(HALF)[1] == time(13)


async def test_a_ticker_with_no_analysis_does_not_keep_the_sweep_busy_to_the_close(fresh_db, monkeypatch):
    monkeypatch.setattr(sw, "_is_capture_window", lambda *a, **k: True)
    for done in (False, False, True):
        await sw.record_iv_history(fresh_db, {"a": {"symbol": "MU", "spot": 11.0}}, None, ["ARM", "MU"])
        assert (sw.state.last_iv_history_date is not None) is done


async def test_a_sweep_stops_reading_when_the_market_closes_under_it(cal, monkeypatch):
    read = []

    async def pairs():
        return [("ARM", "2099-01-02"), ("MU", "2099-01-02"), ("TSLA", "2099-01-02")]

    async def analyze(p, db, sym, exp, **k):
        read.append(sym)
        return {"symbol": sym, "expiration": exp}

    async def nothing(*a, **k):
        return {}

    async def no_rq():
        return set()
    monkeypatch.setattr(sw, "watchlist_union", pairs)
    monkeypatch.setattr(sw, "analyze_symbol", analyze)
    for name in ("roll_expired_watchlist", "compute_regime", "load_research", "_writeback_flow", "process_alerts"):
        monkeypatch.setattr(sw, name, nothing)
    alerts = []

    async def alert(results, *a, **k):
        alerts.append(set(results))
    monkeypatch.setattr(sw, "process_alerts", alert)
    monkeypatch.setattr(sw.supabase_admin, "rq_symbols_active", no_rq)
    monkeypatch.setattr(sw.state, "market_open", True)
    monkeypatch.setattr(sw.simmer_hours, "status", lambda now=None: (len(read) < 2, ""))
    sw.state.latest_by_key["TSLA|2099-01-02"] = {"symbol": "TSLA"}
    assert set(await sw.sweep(cal, None)) == {"ARM|2099-01-02", "MU|2099-01-02"}
    assert read == ["ARM", "MU"] and "TSLA|2099-01-02" in sw.state.latest_by_key
    assert alerts == []                                                       # nor alerts after the close
    monkeypatch.setattr(sw.simmer_hours, "status", lambda now=None: (True, "open"))
    await sw.sweep(cal, None)
    assert len(alerts) == 1 and len(alerts[0]) == 3


def test_no_simmer_code_keeps_its_own_market_clock():
    """The simple weekday 09:30-16:00 clock is not for Simmer: it knows no holiday or half day."""
    from pathlib import Path
    for f in Path(sw.__file__).parent.glob("simmer_*.py"):
        text = f.read_text()
        assert "_is_market_open" not in text and "_seconds_until_open" not in text, f.name
