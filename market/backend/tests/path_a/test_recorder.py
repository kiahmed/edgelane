"""Path A recorder (app/path_a/recorder.py) — round trip, finalize, retention, cap, backfill."""
from __future__ import annotations

import asyncio
import gzip
import threading
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.path_a import recorder as R
from app.path_a.contracts import Bar, Trade
from app.path_a.lab import replay
from app.path_a.recorder import Recorder, RecorderConfig, iter_gzip_lines
from app.path_a.tape import ET

D = date(2026, 12, 9)


def _t(sec, px=10.0, size=100, bid=None, ask=None, day=D):
    t0 = datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET)
    return Trade(ts=t0 + timedelta(seconds=sec), price=px, size=size, bid=bid, ask=ask)


def _b(minute, px=10.0, vol=500, day=D, hour=9, vwap=None):
    t0 = datetime(day.year, day.month, day.day, hour, 30, tzinfo=ET)
    return Bar(ts=t0 + timedelta(minutes=minute), open=px, high=px + 0.1, low=px - 0.1,
               close=px, volume=vol, vwap=vwap)


def test_trade_and_bar_round_trip_part_then_finalize(tmp_path):
    rec = Recorder(tmp_path, config=RecorderConfig(flush_every=3))
    trades = [_t(i, 10 + i / 100, 100 + i, bid=9.99, ask=10.01 if i % 2 else None) for i in range(7)]
    for t in trades:
        rec.record_trade("aapl", t)
    bars = [_b(m, vwap=10.0 if m % 2 else None) for m in range(4)]
    for b in bars:
        rec.record_bar("AAPL", b)
    assert rec.status()["buffered"] == 1 + 1                  # 7 = 3+3+1, 4 = 3+1
    rec.flush()
    part = rec.path("AAPL", D, "trades", part=True)
    assert part.exists() and not rec.path("AAPL", D, "trades").exists()
    assert rec.load_trades("AAPL", D) == trades               # read straight from .part
    assert rec.load_bars("AAPL", D) == bars
    out = rec.finalize_day(D)
    assert out == {"AAPL.trades": 7, "AAPL.bars": 4}
    assert not part.exists() and rec.path("AAPL", D, "trades").exists()
    assert rec.load_trades("AAPL", D) == trades and rec.load_bars("AAPL", D) == bars
    assert not list(tmp_path.rglob("*.tmp"))
    assert rec.tickers(D) == ["AAPL"] and rec.days() == [D]


def test_finalize_is_byte_stable_and_dedupes_bars(tmp_path):
    rec = Recorder(tmp_path)
    rec.record_bar("X", _b(0, 10.0))
    rec.record_bar("X", _b(0, 11.0))                          # the later row wins the minute
    rec.record_bar("X", _b(1, 12.0))
    rec.finalize_day(D)
    a = rec.path("X", D, "bars").read_bytes()
    assert [b.close for b in rec.load_bars("X", D)] == [11.0, 12.0]
    rec.finalize_day(D)                                       # nothing new: no change
    assert rec.path("X", D, "bars").read_bytes() == a


def test_torn_tail_member_is_skipped(tmp_path):
    rec = Recorder(tmp_path)
    rec.record_trade("X", _t(1))
    rec.flush()
    rec.record_trade("X", _t(2))
    rec.flush()
    p = rec.path("X", D, "trades", part=True)
    data = p.read_bytes()
    p.write_bytes(data + gzip.compress(b'{"ts": "x"}\n')[:-6])  # a crash mid-member
    assert [t.ts for t in rec.load_trades("X", D)] == [_t(1).ts, _t(2).ts]
    assert list(iter_gzip_lines(b"garbage")) == []


def test_concurrent_appends_from_threads_and_coroutines(tmp_path):
    rec = Recorder(tmp_path, config=RecorderConfig(flush_every=7))

    def worker(k):
        for i in range(300):
            rec.record_trade("ABC", _t(k * 1000 + i, size=k * 1000 + i + 1))

    async def main():
        ths = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
        for th in ths:
            th.start()
        for _ in range(20):
            await rec.aflush()
        for th in ths:
            th.join()
        await rec.aflush()
    asyncio.run(main())
    got = rec.load_trades("ABC", D)
    assert sorted(t.size for t in got) == sorted(k * 1000 + i + 1 for k in range(4) for i in range(300))


def test_trades_dated_by_et_day(tmp_path):
    rec = Recorder(tmp_path)
    late = Trade(ts=datetime(2026, 12, 9, 19, 59, tzinfo=ET), price=1.0, size=1)
    next_day = Trade(ts=datetime(2026, 12, 10, 4, 0, tzinfo=ET), price=1.0, size=1)
    rec.record_trade("X", late)
    rec.record_trade("X", next_day)
    rec.flush()
    assert rec.days() == [D, date(2026, 12, 10)]


def test_retention_prunes_only_old_day_folders(tmp_path):
    rec = Recorder(tmp_path, config=RecorderConfig(retention_days=120))
    for d in (D - timedelta(days=200), D - timedelta(days=121), D - timedelta(days=120), D):
        rec.record_bar("X", _b(0, day=d))
    rec.flush()
    (tmp_path / "notes").mkdir()                              # not a day folder: left alone
    gone = rec.prune(D)
    assert gone == [D - timedelta(days=200), D - timedelta(days=121)]
    assert rec.days() == [D - timedelta(days=120), D] and (tmp_path / "notes").exists()


def test_disk_cap_removes_oldest_days_then_drops(tmp_path):
    rec = Recorder(tmp_path, config=RecorderConfig(max_bytes=10 ** 9))
    old = [D - timedelta(days=3), D - timedelta(days=2)]
    for d in old:
        for i in range(200):
            rec.record_trade("X", _t(i, size=i + 1, day=d))
    rec.flush()
    used = rec.usage_bytes(refresh=True)
    rec.cfg.max_bytes = used + 50                             # room for almost nothing
    for i in range(200):
        rec.record_trade("X", _t(i, size=i + 1))
    rec.flush()
    assert D in rec.days() and old[0] not in rec.days()       # oldest removed first
    rec.cfg.max_bytes = 10                                    # nothing fits, today kept
    rec.record_trade("X", _t(999))
    rec.flush()
    assert rec.status()["dropped_cap"] == 1 and D in rec.days()


def test_root_never_under_app_or_tests():
    with pytest.raises(ValueError):
        Recorder(R.BACKEND / "app" / "path_a" / "rec")
    with pytest.raises(ValueError):
        Recorder(R.BACKEND / "tests" / "research")


def test_default_data_dir_is_next_to_the_db(tmp_path):
    s = SimpleNamespace(db_path_expanded=tmp_path / "market-prod.duckdb", tradier_mode="live")
    assert R.default_data_dir(s) == tmp_path / "path_a" / "prod" / "recordings"
    s2 = SimpleNamespace(db_path_expanded=tmp_path / "x.duckdb", tradier_mode="live_dev")
    assert R.default_data_dir(s2).parts[-2] == "sandbox"
    rec = Recorder(settings=s)
    assert rec.root == (tmp_path / "path_a" / "prod" / "recordings").resolve()


def test_bad_ticker_is_refused(tmp_path):
    rec = Recorder(tmp_path)
    for bad in ("../x", "", "a b", "X" * 20):
        with pytest.raises(ValueError):
            rec.record_trade(bad, _t(1))


class FakeSource:
    def __init__(self, bars_by, fail=()):
        self.bars_by = bars_by
        self.fail = set(fail)
        self.calls = []

    async def timesales(self, symbol, start, end, interval):
        self.calls.append((symbol, start, end, interval))
        if symbol in self.fail:
            raise RuntimeError("HTTP 500")
        return list(self.bars_by.get(symbol, []))


async def test_backfill_rate_limit_errors_and_merge(tmp_path):
    rec = Recorder(tmp_path)
    rec.record_bar("AAA", _b(0, 1.0))                         # a live bar Tradier will overwrite
    rec.record_bar("AAA", _b(5, 1.5))                         # one Tradier doesn't have
    rec.flush()
    tradier = [_b(0, 2.0), _b(1, 2.1),
               Bar(ts=datetime(2026, 12, 9, 3, 59, tzinfo=ET), open=1, high=1, low=1, close=1,
                   volume=1),                                  # overnight: dropped
               _b(0, 3.0, day=D + timedelta(days=1))]          # another day: dropped
    src = FakeSource({"AAA": tradier, "CCC": [_b(2, 5.0)]}, fail={"BBB"})
    clock = {"t": 0.0}
    sleeps = []

    async def sleep(d):
        sleeps.append(d)
        clock["t"] += d
    out = await rec.backfill_day(src, ["aaa", "BBB", "CCC", "AAA"], D,
                                 sleep=sleep, clock=lambda: clock["t"])
    assert out["AAA"] == 2 and out["CCC"] == 1 and out["BBB"].startswith("error")
    assert [c[0] for c in src.calls] == ["AAA", "BBB", "CCC"]  # deduped tickers
    assert all(c[1] == c[2] == D and c[3] == "1min" for c in src.calls)
    assert sleeps == [0.5, 0.5]                                # ≤ 2 requests / s
    assert [(b.ts.minute, b.close) for b in rec.load_bars("AAA", D)] == [(30, 2.0), (31, 2.1),
                                                                         (35, 1.5)]
    assert not rec.path("AAA", D, "bars", part=True).exists()


def test_bar_file_feeds_the_lab_replay(tmp_path):
    rec = Recorder(tmp_path)
    bars = [_b(m, 10 + (0.5 if m > 40 else 0), vol=1000 if m <= 40 else 20000) for m in range(60)]
    for b in bars:
        rec.record_bar("ABC", b)
    rec.finalize_day(D)
    bf = rec.bar_file("ABC", D, prev_close=9.5, baseline_vol={"09:30": 1000}, baseline_n_days=5)
    assert bf["interval"] == "1min" and bf["prev_close"] == 9.5 and bf["baseline_n_days"] == 5
    back = replay.bars_from_file(bf)
    assert back == bars
    replay.replay_bars("ABC", back, profile=replay.profile_from_file(bf), prev_close=9.5)
