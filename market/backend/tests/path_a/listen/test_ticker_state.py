"""One row per ticker (migration 0063): its last state is rewritten while anyone
watches it, kept as it was when nobody does, and never rolled off."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path

from app.path_a.listen.ports import OptionLeg, OptionSnap
from app.path_a.listen.ticker_state import (
    STORY_MAX, TABLE, TickerState, finite, merge_story, state_of)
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
    """The table as PostgREST treats it: an upsert takes a list of rows and merges the
    given columns into a ticker's row."""

    def __init__(self, rows=None):
        self.rows: dict[str, dict] = {r["ticker"]: dict(r) for r in rows or []}
        self.fail_read = self.fail_write = False
        self.reads = 0
        self.writes: list[list[dict]] = []

    async def select_many(self, table, select="*", filters=None, order=None, limit=None,
                          offset=None):
        assert table == TABLE
        self.reads += 1
        if self.fail_read:
            return None
        if filters:                                            # the day's saved rows
            day = filters["day"][3:]
            return [dict(r) for r in self.rows.values() if r.get("day") == day]
        return [dict(r) for r in self.rows.values()]

    async def upsert_row(self, table, rows, on_conflict):
        assert table == TABLE and on_conflict == "ticker" and isinstance(rows, list)
        assert len({frozenset(r) for r in rows}) == 1          # one set of columns per write
        if self.fail_write:
            return False
        self.writes.append([dict(r) for r in rows])
        for r in rows:
            self.rows[r["ticker"]] = {**self.rows.get(r["ticker"], {}), **r}
        return True


class Mono:
    t = 0.0

    def __call__(self):
        return self.t


def make(bars=None, story=None, rows=None):
    tape = FakeTape(bars if bars is not None else {"TSLA": bars_flat(T0, 5)})
    opts, db, mono = Opts(), DB(rows), Mono()
    live = lambda at: at.astimezone(T0.tzinfo).time() >= et(2026, 12, 22, 9, 33).time()  # noqa: E731
    st = TickerState(tape, opts, db, story=story or (lambda t, d: None), options_live=live,
                     monotonic=mono, clock=lambda: et(2026, 12, 22, 10, 0))
    return st, tape, opts, db, mono


def test_the_state_is_the_days_last_price_range_volume_options_and_story():
    bars = [bar(T0, 100.0, 500, open_=99.0), bar(T0 + timedelta(minutes=1), 103.0, 700, high=104.5),
            bar(T0 + timedelta(minutes=2), 101.5, 300, low=98.25)]
    lines = [{"gist": f"line {i}"} for i in range(STORY_MAX + 5)]
    s = state_of(bars, DAY, snap(et(2026, 12, 22, 9, 40)), lines)
    assert s["day"] == "2026-12-22" and s["price"] == 101.5
    assert s["price_at"] == (T0 + timedelta(minutes=2)).isoformat()
    assert (s["day_open"], s["day_high"], s["day_low"], s["volume"]) == (99.0, 104.5, 98.25, 1500)
    assert s["options"]["t"] == "09:40:00" and len(s["options"]["c"]) == 6
    assert len(s["story"]) == STORY_MAX and s["story"][-1] == lines[-1]
    # another day's bars are not this day's state; a reading of another day is left out
    assert state_of(bars, DAY + timedelta(days=1)) is None
    assert state_of([], DAY) is None
    old = state_of(bars, DAY, snap(et(2026, 12, 21, 15, 0)))
    assert old["options"] is None and old["story"] == []


async def test_one_write_holds_every_followed_ticker_and_who_is_watched():
    st, tape, opts, db, mono = make(
        {"TSLA": bars_flat(T0, 5), "RKLB": bars_flat(T0, 3, px=20.0), "QUIET": []},
        story=lambda t, d: [{"gist": "Tesla recall"}] if t == "TSLA" else None)
    opts.now["TSLA"] = snap(et(2026, 12, 22, 9, 31))             # before the options open
    n = await st.flush(["TSLA", "RKLB", "QUIET", "*"], {"TSLA", "QUIET"}, et(2026, 12, 22, 9, 36))
    assert n == 2 and len(db.writes) == 1                        # one write, QUIET has no bar
    t, r = db.rows["TSLA"], db.rows["RKLB"]
    assert t["watched"] is True and t["price"] == 100.0 and t["story"] == [{"gist": "Tesla recall"}]
    assert t["options"] is None                                  # last night's quotes are not kept
    assert r["watched"] is False and r["price"] == 20.0          # followed for the desk, not watched
    assert "QUIET" not in db.rows
    # throttled to one run per 15 minutes; the closeout forces it
    assert await st.flush(["TSLA"], {"TSLA"}, et(2026, 12, 22, 9, 40)) == 0
    opts.now["TSLA"] = snap(et(2026, 12, 22, 9, 45))
    mono.t = 901
    assert await st.flush(["TSLA"], {"TSLA"}, et(2026, 12, 22, 9, 51)) == 1
    assert db.rows["TSLA"]["options"]["t"] == "09:45:00"
    assert await st.flush(["TSLA"], {"TSLA"}, et(2026, 12, 22, 16, 1), force=True, day=DAY) == 1
    h = st.health()
    assert h["rows_saved"] == 4 and h["errors"] == 0 and h["last_write"]


async def test_an_unwatched_ticker_keeps_its_last_state_and_is_only_marked():
    saved = {"ticker": "MRNA", "description": "Moderna, Inc. Common Stock", "watched": True,
             "day": "2026-12-21", "price": 41.2, "story": [{"gist": "trial data"}]}
    st, tape, opts, db, mono = make(rows=[saved, {"ticker": "OLD", "watched": False, "price": 5.0}])
    # MRNA left every watch list; TSLA is new
    assert await st.sync_watched({"TSLA"}) == 2
    assert db.writes == [[{"ticker": "TSLA", "watched": True}, {"ticker": "MRNA", "watched": False}]]
    m = db.rows["MRNA"]
    assert m["watched"] is False and m["price"] == 41.2 and m["story"] == [{"gist": "trial data"}]
    assert m["description"] == "Moderna, Inc. Common Stock" and m["day"] == "2026-12-21"
    assert db.rows["OLD"] == {"ticker": "OLD", "watched": False, "price": 5.0}      # untouched
    # nothing changed: no write, and the table is not read again
    assert await st.sync_watched({"TSLA"}) == 0 and len(db.writes) == 1 and db.reads == 1
    # watched again by anyone: marked, the old state stands until the day's first write
    assert await st.sync_watched({"TSLA", "MRNA"}) == 1
    assert db.rows["MRNA"]["watched"] is True and db.rows["MRNA"]["price"] == 41.2
    assert st.health()["tickers_kept"] == 3 and st.health()["watched"] == 2


async def test_a_failed_read_or_write_marks_nothing_and_is_tried_again():
    st, tape, opts, db, mono = make(rows=[{"ticker": "MRNA", "watched": True, "price": 41.2}])
    db.fail_read = True
    assert await st.sync_watched(set()) == 0 and db.writes == []     # unknown ≠ unwatched
    db.fail_read, db.fail_write = False, True
    assert await st.sync_watched(set()) == 0 and db.rows["MRNA"]["watched"] is True
    db.fail_write = False
    assert await st.sync_watched(set()) == 1 and db.rows["MRNA"]["watched"] is False
    assert st.health()["errors"] == 2
    # a failed state write is counted, never raised, and told apart from "nothing to do"
    db.fail_write = True
    assert await st.flush(["TSLA"], {"TSLA"}, et(2026, 12, 22, 9, 36)) is None
    assert st.health()["errors"] == 3 and "TSLA" not in db.rows
    assert await st.flush(["TSLA"], {"TSLA"}, et(2026, 12, 22, 9, 37)) == 0     # throttled

    async def boom(*a, **k):
        raise RuntimeError("down")
    db.upsert_row = boom
    assert await st.flush(["TSLA"], {"TSLA"}, et(2026, 12, 22, 9, 36), force=True) is None


# ------------------------------------------- a restart never shortens a row ---

LINES = [{"at": "2026-12-22T14:40:00+00:00", "item_id": "a1", "gist": "recall announced"},
         {"at": "2026-12-22T15:10:00+00:00", "item_id": "a2", "gist": "regulator comment"}]
SAVED = {"ticker": "TSLA", "watched": True, "day": "2026-12-22", "price": 99.0,
         "options": {"t": "15:59:00", "s": 99.0, "e": "2026-12-24", "c": [], "p": []},
         "story": LINES}


def test_story_lines_merge_by_item_in_time_order():
    mine = [{"at": "2026-12-22T15:10:00+00:00", "item_id": "a2", "gist": "regulator comment (updated)"},
            {"at": "2026-12-22T15:30:00+00:00", "item_id": "a3", "gist": "analyst cut"}]
    got = merge_story(LINES, mine)
    assert [x["item_id"] for x in got] == ["a1", "a2", "a3"]
    assert got[1]["gist"].endswith("(updated)")               # ours wins for the same item
    assert merge_story(None, mine) == mine and merge_story("junk", []) == []
    many = [{"at": f"2026-12-22T15:{i:02d}:00+00:00", "item_id": f"x{i}"} for i in range(60)]
    assert len(merge_story(many[:30], many[30:])) == STORY_MAX


async def test_a_restarted_engine_keeps_the_days_saved_story_and_options():
    # a new process: no story lines and no option reading in memory, the day's row is saved
    st, tape, opts, db, mono = make(rows=[SAVED, {"ticker": "OLD", "day": "2026-12-21",
                                                  "story": [{"item_id": "z"}], "price": 5.0}])
    tape.set("OLD", bars_flat(T0, 2, px=6.0))
    assert await st.flush(["TSLA", "OLD"], {"TSLA", "OLD"}, et(2026, 12, 22, 16, 1),
                          force=True, day=DAY) == 2
    t = db.rows["TSLA"]
    assert t["price"] == 100.0                                # the numbers are today's
    assert t["story"] == LINES and t["options"]["t"] == "15:59:00"      # nothing was wiped
    # another day's saved story is not today's: that row starts the day new
    assert db.rows["OLD"]["story"] == [] and db.rows["OLD"]["options"] is None
    # the same process later hears a new line and reads the options: merged, not replaced
    st._story = lambda t, d: [{"at": "2026-12-22T15:50:00+00:00", "item_id": "a3", "gist": "late"}]
    opts.now["TSLA"] = snap(et(2026, 12, 22, 15, 58))
    reads = db.reads
    assert await st.flush(["TSLA"], {"TSLA"}, et(2026, 12, 22, 16, 2), force=True, day=DAY) == 1
    assert [x["item_id"] for x in db.rows["TSLA"]["story"]] == ["a1", "a2", "a3"]
    assert db.rows["TSLA"]["options"]["t"] == "15:58:00" and db.reads == reads    # read once a day


async def test_the_first_write_of_a_day_waits_for_the_saved_rows():
    st, tape, opts, db, mono = make(rows=[SAVED])
    db.fail_read = True
    assert await st.flush(["TSLA"], {"TSLA"}, et(2026, 12, 22, 10, 0), force=True, day=DAY) is None
    assert db.writes == [] and db.rows["TSLA"]["story"] == LINES     # unread: nothing overwritten
    db.fail_read = False
    assert await st.flush(["TSLA"], {"TSLA"}, et(2026, 12, 22, 10, 1), force=True, day=DAY) == 1
    assert db.rows["TSLA"]["story"] == LINES


async def test_one_bad_number_does_not_lose_the_write():
    import json
    nan = float("nan")
    bars = {"TSLA": bars_flat(T0, 3),
            "BADX": [bar(T0, 10.0, 100), bar(T0 + timedelta(minutes=1), nan, 100, open_=10.0,
                                             high=float("inf"), low=9.5)]}
    st, tape, opts, db, mono = make(bars)
    assert await st.flush(["TSLA", "BADX"], {"TSLA", "BADX"}, et(2026, 12, 22, 9, 40)) == 2
    b = db.rows["BADX"]
    assert b["price"] is None and b["day_high"] == 10.0 and b["day_low"] == 9.5
    json.dumps(db.writes[-1], allow_nan=False)                # what the database client sends
    assert db.rows["TSLA"]["price"] == 100.0
    assert finite({"a": [1.0, nan, {"b": float("-inf")}], "c": "x"}) == {"a": [1.0, None, {"b": None}], "c": "x"}


# ------------------------------------------------------------- the service ---

async def _settle(sv, key):
    for _ in range(5):
        t = sv._tasks.get(key)
        if t is not None and not t.done():
            await t
        await asyncio.sleep(0)


async def test_the_service_marks_who_is_watched_but_never_from_an_unread_watch_list():
    from app.path_a.listen.service import STATE_WATCH_KEY
    from tests.path_a.listen.test_service import make as make_svc

    st, tape, opts, db, mono = make(rows=[{"ticker": "MRNA", "watched": True, "price": 41.2}])
    sv, state, _ = make_svc(state=st)
    watch = state.watch
    state.watch = None                                        # the watch list cannot be read
    await sv.step()
    await _settle(sv, STATE_WATCH_KEY)
    assert db.writes == [] and db.rows["MRNA"]["watched"] is True
    state.watch = watch                                       # read: NVDA and TSLA, not MRNA
    sv._refreshed_at = None
    await sv.step()
    await _settle(sv, STATE_WATCH_KEY)
    assert {t for t, r in db.rows.items() if r["watched"]} == set(sv.tickers)
    assert db.rows["MRNA"]["watched"] is False and db.rows["MRNA"]["price"] == 41.2
    # a ticker everyone stopped watching: marked at the next refresh, its state kept
    gone = sorted(sv.tickers)[0]
    db.rows[gone]["price"] = 77.0
    state.watch = [r for r in watch
                   if isinstance(r, dict) and r["symbol"].upper() != gone]
    sv._refreshed_at = None
    await sv.step()
    await _settle(sv, STATE_WATCH_KEY)
    assert db.rows[gone]["watched"] is False and db.rows[gone]["price"] == 77.0
    await sv.shutdown()


async def test_the_state_is_written_while_listening_and_once_more_at_the_closeout():
    from tests.path_a.listen.test_service import NOW, make as make_svc

    day = NOW.astimezone(T0.tzinfo).date()
    start = NOW.replace(second=0, microsecond=0) - timedelta(minutes=10)
    st, tape, opts, db, mono = make({})
    sv, state, _ = make_svc(state=st)
    await sv.step()
    for t in sv.tickers:
        tape.set(t, bars_flat(start, 5, px=50.0))
    mono.t = 1000
    await sv.step()                                           # listening: the 15-minute write
    await _settle(sv, "once:ticker_state")
    assert {t for t, r in db.rows.items() if r.get("price") == 50.0} == set(sv.tickers)
    # the closeout: one more write with the final bars, once per day
    for t in sv.tickers:
        tape.set(t, bars_flat(start, 9, px=51.0))
    await sv._state_close(day)
    assert all(db.rows[t]["price"] == 51.0 and db.rows[t]["volume"] == 9000 for t in sv.tickers)
    n = len(db.writes)
    await sv._state_close(day)
    assert len(db.writes) == n
    assert sv.snapshot()["ticker_state"]["rows_saved"] >= 2 * len(sv.tickers)
    await sv.shutdown()


async def test_a_restart_before_the_closeout_or_midday_does_not_wipe_the_row():
    """Review 2026-12-25, MEDIUM: through the service's own closeout and 15-minute paths."""
    from tests.path_a.listen.test_service import NOW, make as make_svc

    day = NOW.astimezone(T0.tzinfo).date()
    start = NOW.replace(second=0, microsecond=0) - timedelta(minutes=10)
    saved = [{"ticker": t, "watched": True, "day": day.isoformat(), "price": 49.0,
              "options": {"t": "09:59:00", "s": 49.0, "e": "2026-12-24", "c": [], "p": []},
              "story": LINES} for t in ("NVDA", "TSLA")]
    # the evening restart: the closeout's last write runs in a process with an empty memory
    st, tape, opts, db, mono = make({}, rows=saved)
    sv, state, _ = make_svc(state=st)
    await sv.step()
    for t in sv.tickers:
        tape.set(t, bars_flat(start, 9, px=51.0))
    await sv._state_close(day)
    for t in sv.tickers:
        assert db.rows[t]["price"] == 51.0 and db.rows[t]["story"] == LINES
        assert db.rows[t]["options"]["t"] == "09:59:00"
    await sv.shutdown()
    # the midday restart: the next 15-minute write
    st2, tape2, opts2, db2, mono2 = make({}, rows=saved)
    sv2, _, _ = make_svc(state=st2)
    await sv2.step()
    for t in sv2.tickers:
        tape2.set(t, bars_flat(start, 5, px=50.0))
    mono2.t = 1000
    await sv2.step()
    await _settle(sv2, "once:ticker_state")
    for t in sv2.tickers:
        assert db2.rows[t]["price"] == 50.0 and db2.rows[t]["story"] == LINES
        assert db2.rows[t]["options"]["t"] == "09:59:00"
    await sv2.shutdown()


async def test_a_failed_closing_write_is_tried_again_and_the_day_stays_open_until_it_lands():
    from app.path_a.listen import service as SV
    from tests.path_a.listen.test_service import NOW, make as make_svc

    day = NOW.astimezone(T0.tzinfo).date()
    start = NOW.replace(second=0, microsecond=0) - timedelta(minutes=10)
    st, tape, opts, db, mono = make({})
    sv, state, _ = make_svc(state=st)
    await sv.step()
    for t in sv.tickers:
        tape.set(t, bars_flat(start, 9, px=51.0))
    tries = {"n": 0}
    real = db.upsert_row

    async def flaky(table, rows, on_conflict):
        if any("price" in r for r in rows):                   # the state write, not the marks
            tries["n"] += 1
            if tries["n"] < 3:
                return False
        return await real(table, rows, on_conflict)
    db.upsert_row = flaky
    await sv._state_close(day)                                # fails twice, lands on the third
    assert tries["n"] == 3 and sv._state_closed == day
    assert all(db.rows[t]["price"] == 51.0 for t in sv.tickers)
    # every try fails: the day is not marked written, so a later closeout pass tries again
    sv._state_closed = None
    tries["n"] = -10
    await sv._state_close(day)
    assert sv._state_closed is None and tries["n"] == -10 + SV.STATE_CLOSE_TRIES
    tries["n"] = 5
    await sv._state_close(day)
    assert sv._state_closed == day
    await sv.shutdown()


def test_the_closeout_writes_the_state_before_the_days_memory_is_dropped():
    import inspect
    from app.path_a.listen.service import ListenService
    src = inspect.getsource(ListenService.closeout)
    assert src.count("await self._state_close(day)") == 2
    for part in src.split("await self._end_day_memory()")[:2]:
        assert part.rindex("await self._archive_close(day)") < part.rindex("await self._state_close(day)")


def test_build_wires_the_state_writer_and_the_names_share_its_table():
    import inspect
    from app.path_a.listen import store
    src = inspect.getsource(__import__("app.path_a.listen.service", fromlist=["x"]).build_listen)
    assert "TickerState(" in src and "state=state" in src
    assert store.NAMES == TABLE == "pa_ticker_state"


def test_migration_0063_is_additive_locked_down_and_never_rolled_off():
    root = Path(__file__).resolve().parents[5] / "supabase/migrations"
    low = (root / "0063_ticker_state.sql").read_text().lower()
    assert "create table if not exists public.pa_ticker_state" in low
    assert "ticker      text        primary key" in low and "enable row level security" in low
    assert "revoke all on table public.pa_ticker_state from public, anon, authenticated" in low
    assert "drop table" not in low and "alter table public.simmer" not in low
    assert "user_id" not in low and "delete from" not in low
    # the 90-day clean-ups do not know this table
    for f in root.glob("*.sql"):
        if f.name != "0063_ticker_state.sql":
            assert "pa_ticker_state" not in f.read_text().lower(), f.name
    import app.path_a.listen.minute_archive as MA
    assert MA.TABLE != TABLE


def test_a_line_saved_before_a_restart_is_carried_and_never_shown_as_still_going():
    from app.path_a.listen.ticker_state import day_story
    mine = [{"at": "2026-12-22T15:30:00+00:00", "item_id": "a3", "gist": "analyst cut", "live": True}]
    got = day_story([{**x, "live": True} for x in LINES], mine)
    assert [(x["item_id"], x.get("carried"), x["live"]) for x in got] == [
        ("a1", True, False), ("a2", True, False), ("a3", None, True)]
    # a line this process tracks is its own, whatever the saved copy says
    assert day_story([{**LINES[0], "live": False}], [{**LINES[0], "live": True}]) == [{**LINES[0], "live": True}]
    assert day_story(None, mine) == mine and day_story("junk", []) == []


async def test_the_saved_story_is_unknown_until_read_and_read_once():
    st, tape, opts, db, mono = make(rows=[SAVED])
    assert st.saved_story("TSLA", DAY) is None                           # not read: not "none"
    assert await st.load_saved(DAY) is True
    assert st.saved_story("TSLA", DAY) == LINES and st.saved_story("NONE", DAY) == []
    reads = db.reads
    assert await st.load_saved(DAY) is True and db.reads == reads
    db.fail_read = True
    other = DAY + timedelta(days=1)
    assert await st.load_saved(other) is False and st.saved_story("TSLA", other) is None
