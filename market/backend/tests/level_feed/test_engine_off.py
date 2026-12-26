"""Levels mode with the level engine off: Matrix fetches nothing from Tradier;
the engine's next feed request starts it again (owner, 2026-12-25)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app import poller


@pytest.fixture(autouse=True)
def _restore():
    st = poller.state
    saved = (st.level_feed_asked_at, st.engine_off)
    st.level_feed_asked_at, st.engine_off = None, False
    yield
    st.level_feed_asked_at, st.engine_off = saved


def _settings(tmp_path, source="levels", **kw):
    return SimpleNamespace(**{**dict(
        db_path_expanded=tmp_path / "m.duckdb", symbols=["SPX"], poll_interval_sec=15,
        market_hours_tz="America/New_York", should_poll_when_market_closed=False,
        display_when_closed=True, tradier_mode="production", level_feed_enabled=True,
        matrix_decision_source=source), **kw})


async def _run(monkeypatch, s, open_=True, on_sleep=None, loops=4):
    polls, sleeps = [], []

    async def _poll_all(*a, **k):
        polls.append(len(sleeps))

    async def _sleep(sec):
        sleeps.append(sec)
        if on_sleep:
            on_sleep(len(sleeps))
        if len(sleeps) >= loops:
            raise asyncio.CancelledError

    async def _session(*a):
        return poller._FALLBACK_SESSION

    monkeypatch.setattr(poller, "_poll_all", _poll_all)
    monkeypatch.setattr(poller, "matrix_session", _session)
    monkeypatch.setattr(poller, "matrix_market_state", lambda *a: (open_, "open" if open_ else "after_hours"))
    monkeypatch.setattr(poller.asyncio, "sleep", _sleep)
    with pytest.raises(asyncio.CancelledError):
        await poller.poll_loop(object(), None, s)
    return polls


def _ask(ago=0.0):
    poller.state.level_feed_asked_at = poller.monotonic() - ago


@pytest.mark.parametrize("open_", [True, False])
async def test_engine_off_fetches_nothing(monkeypatch, tmp_path, open_):
    poller.state.latest_by_symbol.clear()
    assert await _run(monkeypatch, _settings(tmp_path), open_) == []
    assert poller.state.engine_off


async def test_engine_starting_resumes_polling(monkeypatch, tmp_path):
    polls = await _run(monkeypatch, _settings(tmp_path), on_sleep=lambda n: n == 2 and _ask())
    assert polls == [2, 3] and not poller.state.engine_off


async def test_engine_stopping_pauses(monkeypatch, tmp_path):
    _ask()
    polls = await _run(monkeypatch, _settings(tmp_path),
                       on_sleep=lambda n: n == 2 and _ask(poller.LEVEL_IDLE_SEC + 1))
    assert polls == [0, 1] and poller.state.engine_off


async def test_a_short_gap_keeps_polling(monkeypatch, tmp_path):
    _ask(30)
    assert len(await _run(monkeypatch, _settings(tmp_path))) == 4


async def test_engine_mode_and_poll_anytime_are_unchanged(monkeypatch, tmp_path):
    assert len(await _run(monkeypatch, _settings(tmp_path, source="engine"))) == 4
    assert len(await _run(monkeypatch, _settings(tmp_path, should_poll_when_market_closed=True))) == 4
