"""Self-cleaning (retention.py) + the closing day summary (coverage, premium)."""
from __future__ import annotations

from datetime import date, datetime, timezone

from level_engine.store import MemoryStore

from ._brain_sim import Sim, drift, reclaim_upper

D1, D2, D3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)


def _seed(store, d):
    ts = datetime(d.year, d.month, d.day, 15, 0, tzinfo=timezone.utc)
    store.insert_tick({"trade_date": d, "ts": ts, "spx": 7000.0})
    for t in ("evidence", "beliefs", "level_state"):
        store.insert(t, {"trade_date": d, "ts": ts})
    store.insert("legs", {"id": f"{d}:1", "trade_date": d, "opened_at": ts})


def test_memory_retention_keeps_today_and_n_tick_days():
    s = MemoryStore()
    for d in (D1, D2, D3):
        _seed(s, d)
    out = s.apply_retention(D3, keep_tick_days=2)
    assert out == {"lvl_evidence": 2, "lvl_beliefs": 2, "lvl_level_state": 2, "lvl_ticks": 1}
    assert {r["trade_date"] for r in s.rows["evidence"]} == {D3}
    assert {t["trade_date"] for t in s.ticks} == {D2, D3}       # replay source kept
    assert len(s.rows["legs"]) == 3                             # grading history kept


def test_day_summary_carries_coverage_and_the_closing_premium_read():
    s = Sim()
    s.flow[(7040.0, "call")] = (0.0005, 40, "ask")
    reclaim_upper(s)
    out = s.tick(7029, session_close=True)
    ds = out.day_summary
    cov = ds["coverage"]
    assert cov["polls"] == len(s.outs) and cov["max_gap_min"] < 1.0
    assert cov["first_ts"] < cov["last_ts"]
    prem = ds["premium"]
    assert {l["name"] for l in prem["levels"]} == {"W", "L", "U", "Y"}
    assert next(l for l in prem["levels"] if l["name"] == "Y")["label"] == "pull"
    assert prem["net_call_contracts"] > 0 and prem["atm_iv"] is not None


def test_runner_cleans_up_after_the_close():
    """TickRunner: the day summary write is followed by retention (no cron)."""
    from level_engine.config import LevelConfig
    from level_engine.tick import TickRunner
    store = MemoryStore()
    _seed(store, D1)
    calls = []
    real = store.apply_retention

    def spy(today, keep):
        calls.append((today, keep))
        return real(today, keep)
    store.apply_retention = spy
    r = TickRunner(LevelConfig(), store)

    class Out:
        evidence = []
        belief = None
        pick = None
        leg_open = None
        leg_updates = []
        day_summary = {"close": 7000.0}
    r._absorb(D2, datetime(2026, 12, 2, 21, 0, tzinfo=timezone.utc), Out())
    assert calls == [(D2, LevelConfig().replay_keep_days)]
    assert not store.rows["evidence"]                         # D1's raw rows gone
    assert store.get_day_summary(D2) is not None


def test_drift_only_day_has_coverage_too():
    s = Sim()
    s.run(drift(7010.0, 20))
    out = s.tick(7010.0, session_close=True)
    assert out.day_summary["coverage"]["polls"] == 21


def test_boolean_config_words_parse():
    import pytest
    from level_engine.config import ConfigError, from_mapping
    assert from_mapping({"THESIS_LOCK": "false"}).thesis_lock is False
    assert from_mapping({"OPEN_WAIT": "OFF"}).open_wait is False
    assert from_mapping({"THESIS_LOCK": "true"}).thesis_lock is True
    with pytest.raises(ConfigError):
        from_mapping({"THESIS_LOCK": "maybe"})


def test_stats_since_cuts_the_graded_record():
    import pytest
    from level_engine.config import ConfigError, from_mapping
    s = MemoryStore()
    for d in (D1, D2, D3):
        s.insert("legs", {"id": f"{d}:1", "trade_date": d, "result": "loss",
                          "opened_at": datetime(d.year, d.month, d.day, 15, tzinfo=timezone.utc)})
    assert [r["trade_date"] for r in s.list_recent_legs(10, since=D2)] == [D3, D2]
    assert len(s.list_recent_legs(10)) == 3
    assert from_mapping({"STATS_SINCE": "2026-12-04"}).stats_since == "2026-12-04"
    with pytest.raises(ConfigError):
        from_mapping({"STATS_SINCE": "Dec 4"})
