"""Market direction readings (app/simmer_market_direction.py, spec §9.5)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app import simmer_market_direction as md

T0 = datetime(2026, 12, 21, 14, 30, tzinfo=timezone.utc)          # 09:30 ET


def at(m):
    return T0 + timedelta(minutes=m)


def test_breadth_labels():
    assert [md.breadth_label(x) for x in (0.6, 0.59, 0.41, 0.4, None)] == \
        ["bullish", "neutral", "neutral", "bearish", None]


def test_a_new_reading_counts_only_after_it_held_15_minutes():
    t = md.Tracker()
    t.observe("bullish", at(0))
    assert t.settled == "bullish"                              # the first one counts at once
    t.observe("mild_bearish", at(5))
    t.observe("mild_bearish", at(15))
    assert t.settled == "bullish"                              # 10 min: not yet
    t.observe("bullish", at(18))                               # flipped back: never counted
    t.observe("neutral", at(20))
    t.observe("neutral", at(35))
    assert (t.settled, t.changes) == ("neutral", 1)
    t.observe("junk", at(40))
    assert t.latest == "neutral"                               # unknown labels ignored


def test_a_source_gone_quiet_gives_no_bias():
    t = md.Tracker()
    t.observe("bullish", at(0))
    assert t.view(at(19))["settled"] == "bullish"
    assert t.view(at(21))["settled"] is None


def _install(monkeypatch, matrix=None, breadth=None, rows=None):
    saved = []

    async def save(row):
        saved.append(row); return True

    async def fb():
        return breadth

    async def sel(table, select="*", filters=None, **kw):
        return (rows or []) if filters["session_date"] == "eq.2026-12-21" else []
    monkeypatch.setattr(md, "_save", save)
    monkeypatch.setattr(md, "fetch_breadth", fb)
    async def mr(now=None):
        return matrix
    monkeypatch.setattr(md, "matrix_reading", mr)
    monkeypatch.setattr(md.supabase_admin, "select_many", sel)
    return saved


_B = {"status": "ok", "equal_weight_pct": 0.83, "cap_weight_pct": 0.91,
      "advancers": 84, "decliners": 17, "measured": 101, "breadth_state": "broad"}


async def test_tick_records_matrix_changes_and_breadth_every_5_minutes(monkeypatch):
    saved = _install(monkeypatch, {"label": "neutral", "symbol": "SPX", "score": 5}, _B)
    for m in (0, 1, 3, 5, 6):
        await md.tick("2026-12-21", at(m))
    assert [(r["source"], r["label"]) for r in saved] == \
        [("matrix", "neutral"), ("rq_breadth", "bullish"), ("matrix", "neutral"), ("rq_breadth", "bullish")]
    assert saved[1]["equal_pct"] == 0.83 and saved[1]["advancers"] == 84
    async def mr2(now=None):
        return {"label": "mild_bullish", "symbol": "SPX", "score": 25}
    monkeypatch.setattr(md, "matrix_reading", mr2)
    await md.tick("2026-12-21", at(7))
    assert saved[-1]["label"] == "mild_bullish"                # a change → a row
    assert md.settled("matrix", at(8)) == "neutral"            # not settled yet
    assert md.settled("rq_breadth", at(8)) == "bullish"


async def test_a_restart_rebuilds_today_from_the_table(monkeypatch):
    rows = [{"at": at(0).isoformat(), "source": "rq_breadth", "label": "bearish"},
            {"at": at(5).isoformat(), "source": "rq_breadth", "label": "neutral"},
            {"at": at(25).isoformat(), "source": "rq_breadth", "label": "neutral"}]
    saved = _install(monkeypatch, None, None, rows)
    await md.tick("2026-12-21", at(26))
    assert (md.settled("rq_breadth", at(26)), md.changes("rq_breadth")) == ("neutral", 1)
    assert saved == []                                         # 5 min since the last read: none due
    await md.tick("2026-12-22", at(30))                        # a new day starts fresh
    assert md.settled("rq_breadth", at(30)) is None


async def test_a_failed_breadth_read_waits_a_full_interval(monkeypatch):
    saved = _install(monkeypatch, None, None)
    await md.tick("2026-12-21", at(0))
    _install(monkeypatch, None, _B)
    await md.tick("2026-12-21", at(2))
    assert saved == [] and md.settled("rq_breadth", at(2)) is None


def test_after_a_gap_an_old_settled_reading_is_not_revived():
    t = md.Tracker()
    t.observe("bullish", at(0))
    t.observe("bearish", at(150))                              # 2.5 h later
    assert t.settled == "bearish"


async def test_matrix_rows_on_change_and_every_5_minutes(monkeypatch):
    saved = _install(monkeypatch, {"label": "neutral", "symbol": "SPX", "score": 5})
    for m in (0, 2, 4, 5, 7, 10):
        await md.tick("2026-12-21", at(m))
    assert [r["at"] for r in saved if r["source"] == "matrix"] == [at(0).isoformat(), at(5).isoformat(),
                                                                   at(10).isoformat()]


async def test_a_bad_row_is_skipped_not_the_whole_rebuild(monkeypatch):
    rows = [{"at": at(0).isoformat(), "source": "rq_breadth", "label": "bearish"},
            {"at": "garbage", "source": "rq_breadth", "label": "bullish"},
            {"at": at(1).isoformat(), "source": "nope", "label": "bullish"}]
    _install(monkeypatch, None, None, rows)
    await md.tick("2026-12-21", at(2))
    assert md.settled("rq_breadth", at(2)) == "bearish"


async def test_a_failed_rebuild_is_retried(monkeypatch):
    calls = []
    rows = [{"at": at(0).isoformat(), "source": "rq_breadth", "label": "bearish"}]

    async def sel(table, select="*", filters=None, **kw):
        calls.append(1)
        return None if len(calls) == 1 else rows
    _install(monkeypatch)
    monkeypatch.setattr(md.supabase_admin, "select_many", sel)
    await md.tick("2026-12-21", at(1))
    assert md.settled("rq_breadth", at(1)) is None
    await md.tick("2026-12-21", at(2))
    assert len(calls) == 2 and md.settled("rq_breadth", at(2)) == "bearish"


async def test_matrix_reads_the_level_engine_bias_on_spx_in_levels_mode(monkeypatch):
    from app import level_pick, level_view
    seen = []

    async def fd(settings, symbol, **kw):
        seen.append(symbol)
        return {"bias": {"bias_label": "mild_bearish", "directional_score": -31.0}}
    monkeypatch.setattr(level_view, "levels_mode", lambda s: True)
    monkeypatch.setattr(level_pick, "fetch_decision", fd)
    assert await md.matrix_reading() == {"label": "mild_bearish", "symbol": "SPX", "score": -31.0}
    assert seen == ["SPX"]

    async def down(settings, symbol, **kw):
        return None
    monkeypatch.setattr(level_pick, "fetch_decision", down)
    assert await md.matrix_reading() is None                   # level engine down → no reading


async def test_matrix_reads_the_poller_spx_label_outside_levels_mode(monkeypatch):
    from app import core_boot, level_view
    from app.poller import state
    monkeypatch.setattr(level_view, "levels_mode", lambda s: False)
    now = datetime.now(timezone.utc)
    monkeypatch.setitem(state.latest_by_symbol, "SPX", {"bias": {"bias_label": "bullish",
                                                                 "directional_score": 70}})
    monkeypatch.setitem(state.last_poll_at, "SPX", now.isoformat())
    # Simmer never imports the poller: it reads Matrix's bias through the hook the
    # starter sets when both run in one process (role `all`) — core_boot.matrix_bias
    monkeypatch.setattr(md, "engine_bias", core_boot.matrix_bias)
    assert (await md.matrix_reading(now))["label"] == "bullish"
    # stale poll → no reading, as before
    monkeypatch.setitem(state.last_poll_at, "SPX", (now - timedelta(seconds=md.MATRIX_MAX_AGE + 5)).isoformat())
    assert await md.matrix_reading(now) is None
    # a Simmer-only process has no Matrix in it: no reading (and it refuses to start
    # in engine mode at all — simmer_boot.check)
    monkeypatch.setattr(md, "engine_bias", None)
    monkeypatch.setitem(state.last_poll_at, "SPX", now.isoformat())
    assert await md.matrix_reading(now) is None
