"""The minute archive (migration 0061): the day's 1-min bars and option snapshots per
ticker, from memory only, merged across restarts, rolled off after 90 days."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from app.path_a.listen.minute_archive import (
    MinuteArchive, TABLE, merge_options, pack_bars, pack_snap)
from app.path_a.listen.ports import OptionLeg, OptionSnap
from tests.path_a.listen.fakes_analyst import FakeTape, bar, bars_flat, et

DAY = date(2026, 12, 22)
T0 = et(2026, 12, 22, 9, 30)


def snap(at, spot=100.0, sym="TSLA"):
    calls = tuple(OptionLeg(k, 2.0, 2.2, 50, f"{sym}C{k}", 300) for k in range(94, 107))
    puts = tuple(OptionLeg(k, 1.0, 1.1, 40, f"{sym}P{k}", 200) for k in range(94, 107))
    return OptionSnap(sym, at, spot, "2026-12-24", calls, puts)


class Opts:
    def __init__(self):
        self.now: dict[str, OptionSnap] = {}

    def latest(self, ticker):
        return self.now.get(ticker)


class DB:
    def __init__(self):
        self.rows: dict[tuple, dict] = {}
        self.fail_read = self.fail_write = False
        self.reads = self.writes = 0
        self.deleted: list[dict] = []
        self.rpc_result = 3                    # rows the clean-up function says it removed

    async def select_many(self, table, select="*", filters=None, **kw):
        assert table == TABLE
        self.reads += 1
        if self.fail_read:
            return None
        k = (filters["ticker"][3:], filters["day"][3:])
        return [dict(self.rows[k])] if k in self.rows else []

    async def upsert_row(self, table, row, on_conflict):
        assert table == TABLE and on_conflict == "ticker,day"
        self.writes += 1
        if self.fail_write:
            return False
        k = (row["ticker"], row["day"])
        self.rows[k] = {**self.rows.get(k, {}), **row}
        return True

    async def delete_rows(self, table, filters):          # the clean-up never deletes plainly
        raise AssertionError("a plain delete would remove the kept test-trade days")

    async def _rpc(self, fn, payload):
        assert fn == "pa_minute_roll_off"
        self.deleted.append(payload)
        return self.rpc_result


class Mono:
    t = 0.0

    def __call__(self):
        return self.t


def archive(bars=None, **kw):
    tape = FakeTape({"TSLA": bars if bars is not None else bars_flat(T0, 5)})
    opts, db, mono = Opts(), DB(), Mono()
    live = lambda at: at.astimezone(T0.tzinfo).time() >= et(2026, 12, 22, 9, 33).time()  # noqa: E731
    return MinuteArchive(tape, opts, db, options_live=live, monotonic=mono, **kw), tape, opts, db, mono


def test_pack_bars_and_snapshot():
    bs = bars_flat(T0 - timedelta(days=1), 2) + [bar(T0, 100.12345, 1500, high=100.5, low=99.9)]
    assert pack_bars(bs, DAY) == [[570, 100.1235, 100.5, 99.9, 100.1235, 1500]]
    p = pack_snap(snap(et(2026, 12, 22, 10, 0, 5), spot=100.4))
    assert p["t"] == "10:00:05" and p["s"] == 100.4 and p["e"] == "2026-12-24"
    assert [c[0] for c in p["c"]] == [98, 99, 100, 101, 102, 103]       # 3 each side of 100.4
    assert p["c"][0] == [98.0, 2.0, 2.2, 50, 300] and len(p["p"]) == 6
    assert merge_options([{"t": "10:10:00", "s": 1}, "junk"], [{"t": "10:00:00"}, {"t": "10:10:00", "s": 2}]) \
        == [{"t": "10:00:00"}, {"t": "10:10:00", "s": 2}]


async def test_flush_writes_one_row_per_ticker_and_throttles():
    a, tape, opts, db, mono = archive()
    opts.now["TSLA"] = snap(et(2026, 12, 22, 9, 31))                    # before 09:33: skipped
    assert a.collect(["TSLA"]) == 0
    opts.now["TSLA"] = snap(et(2026, 12, 22, 9, 40))
    assert a.collect(["TSLA"]) == 1 and a.collect(["TSLA"]) == 0        # the same one: once
    now = et(2026, 12, 22, 9, 41)
    assert await a.flush(["TSLA", "tsla", "NVDA"], now) == 1            # NVDA: nothing to save
    row = db.rows[("TSLA", "2026-12-22")]
    assert row["bars_n"] == 5 and row["options_n"] == 1 and row["bars"][0][0] == 570
    assert await a.flush(["TSLA"], now) == 0                            # inside 15 min
    mono.t = 901
    tape.set("TSLA", bars_flat(T0, 20))
    opts.now["TSLA"] = snap(et(2026, 12, 22, 9, 50))
    assert await a.flush(["TSLA"], now) == 1
    row = db.rows[("TSLA", "2026-12-22")]
    assert row["bars_n"] == 20 and [o["t"] for o in row["options"]] == ["09:40:00", "09:50:00"]
    assert db.reads == 1                                                # merged once a day
    assert await a.flush(["TSLA"], now, force=True) == 1                # the closeout's write
    assert a.health()["rows_saved"] == 3


async def test_a_restart_never_shortens_a_saved_row():
    a, tape, opts, db, mono = archive(bars=bars_flat(T0, 3))
    db.rows[("TSLA", "2026-12-22")] = {
        "ticker": "TSLA", "day": "2026-12-22", "bars": [[570 + i, 1, 1, 1, 1, 9] for i in range(40)],
        "bars_n": 40, "options": [{"t": "09:40:00", "s": 99.0}], "options_n": 1}
    opts.now["TSLA"] = snap(et(2026, 12, 22, 10, 30))
    assert await a.flush(["TSLA"], et(2026, 12, 22, 10, 31)) == 1
    row = db.rows[("TSLA", "2026-12-22")]
    assert row["bars_n"] == 40 and len(row["bars"]) == 40               # the longer one stays
    assert [o["t"] for o in row["options"]] == ["09:40:00", "10:30:00"]
    tape.set("TSLA", bars_flat(T0, 61))                                 # the tape caught up
    assert await a.flush(["TSLA"], et(2026, 12, 22, 10, 46), force=True) == 1
    assert db.rows[("TSLA", "2026-12-22")]["bars_n"] == 61


async def test_failed_read_or_write_is_retried_and_never_raises():
    a, tape, opts, db, mono = archive()
    db.fail_read = True
    assert await a.flush(["TSLA"], et(2026, 12, 22, 10, 0)) == 0 and db.writes == 0
    db.fail_read, db.fail_write = False, True
    assert await a.flush(["TSLA"], et(2026, 12, 22, 10, 0), force=True) == 0
    db.fail_write = False
    assert await a.flush(["TSLA"], et(2026, 12, 22, 10, 0), force=True) == 1
    assert a.health()["errors"] == 2 and db.reads == 2

    class Boom:
        def bars(self, t):
            raise RuntimeError("x")
    a._tape = Boom()
    assert await a.flush(["TSLA"], et(2026, 12, 22, 10, 0), force=True) == 0


async def test_roll_off_once_a_day_at_90_days():
    a, _, _, db, _ = archive()
    assert await a.roll_off(et(2026, 12, 22, 16, 25)) is True
    assert db.deleted == [{"p_before": "2026-09-23"}] and a.deleted_rows == 3
    assert await a.roll_off(et(2026, 12, 22, 16, 40)) is None
    assert await a.roll_off(et(2026, 12, 23, 16, 25)) is True and len(db.deleted) == 2
    short, _, _, db2, _ = archive(keep_days=1)                          # never under a week
    await short.roll_off(et(2026, 12, 22, 16, 25))
    assert db2.deleted == [{"p_before": "2026-12-15"}]


@pytest.mark.parametrize("answer", [None, [], "x", True, -1])
async def test_a_clean_up_the_database_did_not_confirm_deletes_nothing_and_is_tried_again(answer):
    """Owner, 2026-12-29: the test trades' minute data is kept for good. Only the database
    function knows which days those are, so there is no plain delete to fall back on."""
    a, _, _, db, _ = archive()
    db.rpc_result = answer
    assert await a.roll_off(et(2026, 12, 22, 16, 25)) is False
    assert a.deleted_before is None and "roll off" in str(a.health())
    db.rpc_result = [{"pa_minute_roll_off": 0}]                         # nothing old enough: fine
    assert await a.roll_off(et(2026, 12, 22, 16, 30)) is True and a.deleted_rows == 0


async def test_yesterdays_memory_is_dropped_after_the_day_changes():
    a, tape, opts, db, mono = archive()
    opts.now["TSLA"] = snap(et(2026, 12, 22, 10, 0))
    await a.flush(["TSLA"], et(2026, 12, 22, 10, 1))
    tape.set("TSLA", [bar(et(2026, 12, 23, 9, 30), 101, 10)])
    await a.flush(["TSLA"], et(2026, 12, 23, 9, 31), force=True)
    assert a.health()["option_snapshots_held"] == 0
    assert db.rows[("TSLA", "2026-12-23")]["bars_n"] == 1
    assert db.rows[("TSLA", "2026-12-22")]["options_n"] == 1            # untouched


def test_migration_0061_is_additive_and_locked_down():
    sql = (Path(__file__).resolve().parents[5] / "supabase/migrations/0061_minute_data.sql").read_text()
    low = sql.lower()
    assert "create table if not exists public.pa_minute_data" in low
    assert "primary key (ticker, day)" in low and "enable row level security" in low
    assert "revoke all on table public.pa_minute_data from public, anon, authenticated" in low
    assert "drop table" not in low and "alter table public.simmer" not in low
    assert "user_id" not in low


async def test_the_closeouts_write_reads_the_last_bars_once_more():
    a, tape, opts, db, mono = archive(bars=bars_flat(T0, 388))
    seen = []

    async def refresh(sym):
        seen.append(sym)
        if sym == "NVDA":
            raise RuntimeError("down")                                  # still writes what it has
        tape.set(sym, bars_flat(T0, 390))
    a._refresh = refresh
    tape.set("NVDA", bars_flat(T0, 100))
    assert await a.flush(["TSLA", "NVDA"], et(2026, 12, 22, 10, 0)) == 2 and seen == []
    assert await a.flush(["TSLA", "NVDA"], et(2026, 12, 22, 16, 25), force=True, complete=True) == 2
    assert seen == ["NVDA", "TSLA"]
    assert db.rows[("TSLA", "2026-12-22")]["bars_n"] == 390
    assert db.rows[("NVDA", "2026-12-22")]["bars_n"] == 100


async def test_service_drives_the_archive():
    import asyncio
    from tests.path_a.listen.test_desk import svc

    class Arch:
        def __init__(self):
            self.collected, self.flushed, self.rolled, self.is_due = [], [], 0, True

        def collect(self, syms, now=None):
            self.collected.append(list(syms))

        def due(self):
            return self.is_due

        async def flush(self, syms, now=None, **kw):
            self.flushed.append((list(syms), kw))
            self.is_due = False
            return len(syms)

        async def roll_off(self, now=None):
            self.rolled += 1
            return True

        def health(self):
            return {"state": "on"}

    sv, _, _, _ = svc(watch=("TSLA", "NVDA"))
    arch = sv.parts.archive = Arch()
    await sv.step()
    await asyncio.sleep(0)
    assert arch.collected[-1] == ["NVDA", "TSLA"]
    assert arch.flushed == [(["NVDA", "TSLA"], {})]
    await sv.step()                                           # not due: collected, not written
    await asyncio.sleep(0)
    assert len(arch.collected) == 2 and len(arch.flushed) == 1
    assert sv.snapshot()["minute_data"] == {"state": "on"}
    await sv._archive_close(DAY)                              # the closeout's last write
    assert arch.flushed[-1][1] == {"force": True, "day": DAY, "complete": True}
    assert arch.rolled == 1

    class Bad(Arch):
        def collect(self, syms, now=None):
            raise RuntimeError("x")

        async def flush(self, *a, **k):
            raise RuntimeError("y")
    sv.parts.archive = Bad()
    await sv.step()                                           # never breaks the loop
    await sv._archive_close(DAY)
    await sv.shutdown()


def test_build_wires_the_archive_and_latest_snapshot():
    from app.path_a.listen.market import OptionsWatch
    import inspect
    assert "latest" in dir(OptionsWatch)
    src = inspect.getsource(__import__("app.path_a.listen.service", fromlist=["x"]).build_listen)
    assert "MinuteArchive(" in src and "archive=archive" in src


async def test_a_snapshot_collected_during_the_first_read_is_kept():
    """Review batch 15, LOW 2."""
    a, tape, opts, db, mono = archive()
    real = db.select_many

    async def slow_read(*args, **kw):
        opts.now["TSLA"] = snap(et(2026, 12, 22, 10, 5))
        a.collect(["TSLA"])                                   # arrives while the read waits
        return await real(*args, **kw)
    db.select_many = slow_read
    assert await a.flush(["TSLA"], et(2026, 12, 22, 10, 6)) == 1
    assert [o["t"] for o in db.rows[("TSLA", "2026-12-22")]["options"]] == ["10:05:00"]
    assert a.health()["option_snapshots_held"] == 1


async def test_the_closeouts_last_write_runs_once_and_is_bounded(monkeypatch):
    import asyncio
    from app.path_a.listen import service as SV
    from tests.path_a.listen.test_desk import svc

    class Slow:
        def __init__(self):
            self.calls = 0

        async def flush(self, *a, **k):
            self.calls += 1
            await asyncio.sleep(5)

        async def roll_off(self, now=None):
            return True
    monkeypatch.setattr(SV, "ARCHIVE_CLOSE_MAX_S", 0.05)
    sv, _, _, _ = svc()
    arch = sv.parts.archive = Slow()
    await sv._archive_close(DAY)                              # cut off, never raises
    assert arch.calls == 1 and sv.errors.get("archive")
    await sv._archive_close(DAY)                              # the same day: not again
    assert arch.calls == 1
    await sv._archive_close(DAY + timedelta(days=1))
    assert arch.calls == 2
    await sv.shutdown()


async def test_the_90_day_clean_up_runs_once_a_day_after_the_closeout(monkeypatch):
    """Owner, 2026-12-23: switch the listeners' 90-day clean-up on."""
    import asyncio
    from app.path_a.listen import service as SV
    from app.path_a.listen.store import KEEP_DAYS, ListenStore
    from tests.path_a.listen.test_desk import svc

    class Client:
        def __init__(self, out):
            self.out, self.calls = out, []

        async def _rpc(self, fn, payload):
            self.calls.append((fn, payload))
            if isinstance(self.out, Exception):
                raise self.out
            return self.out
    c = Client(41)
    assert await ListenStore(c).roll_off() == 41 and KEEP_DAYS == 90
    assert c.calls == [("pa_roll_off", {"keep_days": 90})]
    assert await ListenStore(Client([{"pa_roll_off": 3}])).roll_off() == 3
    assert await ListenStore(Client(None)).roll_off() is None
    assert await ListenStore(Client(RuntimeError("x"))).roll_off() is None
    low = Client(0)
    await ListenStore(low).roll_off(keep_days=1)              # never under a week
    assert low.calls[0][1] == {"keep_days": 7}

    sv, _, _, _ = svc()
    runs = []

    async def roll():
        runs.append(1)
        return 5
    sv.store.roll_off = roll
    await sv._roll_off_history(DAY)
    await sv._roll_off_history(DAY)                           # the same day: once
    assert len(runs) == 1
    assert sv.snapshot()["history_roll_off"] == {"day": "2026-12-22", "deleted": 5, "ok": True}
    await sv._roll_off_history(DAY + timedelta(days=1))
    assert len(runs) == 2

    async def slow():
        await asyncio.sleep(5)
    monkeypatch.setattr(SV, "ROLL_OFF_MAX_S", 0.05)
    sv.store.roll_off = slow
    await sv._roll_off_history(DAY + timedelta(days=2))       # bounded, never raises
    assert sv.last_roll_off["ok"] is False and sv.errors.get("roll_off")
    await sv.shutdown()


def test_the_closeout_calls_the_clean_up_only_for_a_live_day():
    import inspect
    from app.path_a.listen.service import ListenService
    src = inspect.getsource(ListenService.closeout)
    assert src.count("await self._roll_off_history(day)") == 2
    for part in src.split("await self._roll_off_history(day)")[:2]:
        assert "if live:" in part


# ------------------- a watchlist change is followed right away (owner, 2026-12-23) ----

async def test_a_watchlist_change_is_followed_within_seconds(monkeypatch):
    """A ticker added on the dashboard used to reach the Listeners page only at the
    next one-minute re-read."""
    import asyncio
    from types import SimpleNamespace
    from app.path_a.listen import service as SV
    from app.routes import simmer as R
    from tests.path_a.listen.test_desk import svc

    sv, _, _, _ = svc(watch=("TSLA",))
    await sv.step()
    assert sorted(sv.targets.symbols) == ["TSLA"]
    rows = [{"symbol": "TSLA", "active": True, "source": "user"},
            {"symbol": "SPCX", "active": True, "source": "user"}]

    async def select_many(table, *a, **k):
        return rows if table == "simmer_watchlist" else []
    sv._select_many = select_many
    await sv.step()                                           # inside the minute: not re-read
    assert "SPCX" not in sv.targets.symbols
    assert sv.nudge() is True                                 # the route's call
    for _ in range(20):
        await asyncio.sleep(0)
        if "SPCX" in sv.targets.symbols:
            break
    t = sv._tasks.get("once:nudge")
    if t is not None:
        await t
    assert "SPCX" in sv.targets.symbols
    # a burst starts one refresh; the rest ride the next tick (which re-reads)
    assert sv.nudge() is False and sv._refreshed_at is None
    rows.append({"symbol": "NVDA", "active": True, "source": "user"})
    await sv.step()
    assert "NVDA" in sv.targets.symbols

    # the route helper: calls the service when there is one, never raises
    calls = []
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        path_a_listen=SimpleNamespace(nudge=lambda: calls.append(1)))))
    R._nudge_listeners(req)
    assert calls == [1]
    R._nudge_listeners(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())))

    def boom():
        raise RuntimeError("x")
    R._nudge_listeners(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        path_a_listen=SimpleNamespace(nudge=boom)))))
    await sv.shutdown()


def test_the_watchlist_routes_tell_the_listeners():
    import inspect
    from app.routes import simmer as R
    for fn in (R.post_watchlist, R.delete_watchlist, R.patch_watchlist):
        assert "_nudge_listeners(request)" in inspect.getsource(fn)
        assert "request" in inspect.signature(fn).parameters


async def test_a_nudged_step_never_cancels_itself_and_counts_its_failure():
    """Review 2026-12-23, LOW: a nudged step that stops everything runs inside one of
    the tasks it is stopping."""
    import asyncio
    from tests.path_a.listen.test_desk import svc

    sv, _, _, _ = svc(watch=("TSLA",))
    seen = {}

    async def stop_all():
        me = asyncio.current_task()
        for key in list(sv._tasks):
            await sv._cancel(key)
        await asyncio.sleep(0)                                # a cancel would land here
        seen["cancelled"] = me.cancelled() or me.cancelling() > 0
    sv._tasks["once:nudge"] = t = asyncio.create_task(stop_all())
    await t
    assert seen == {"cancelled": False} and "once:nudge" not in sv._tasks

    async def boom():
        raise RuntimeError("x")
    sv.step = boom
    assert sv.nudge() is True
    await sv._tasks["once:nudge"]                             # does not raise
    assert sv.errors.get("nudge") == 1
    await sv.shutdown()
