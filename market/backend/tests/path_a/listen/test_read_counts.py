"""The daily reads of the Bitcoin listener and the repo watch survive a restart (owner,
2026-12-31: like the X cost; the next day gets its full number again)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.path_a.listen import btc as B
from app.path_a.listen import llm as L
from app.path_a.listen import repo_watch as W
from app.path_a.listen import repos as R
from app.path_a.listen.service import et_midnight
from app.path_a.listen.settings import BtcSettings, RepoSettings
from app.path_a.listen.store import ListenStore
from tests.path_a.listen.test_btc import ANSWER, NOW, Clock, Model, listener, thread
from tests.path_a.listen.test_llm import make, settings
from tests.path_a.listen.test_repo_watch import SCAN_YES, _gem

KINDS = ["btc", "repo"]


class Saved:
    """The saved calls, as the database counts them."""

    def __init__(self, now, rows=()):
        self.rows, self.fail, self.asked, self.now = list(rows), False, 0, now

    async def save(self, row):
        self.rows.append((datetime.fromisoformat(row["ts"]), row["stage"]))

    async def count(self, now, stage):
        self.asked += 1
        await asyncio.sleep(0)
        if self.fail:
            return None
        return sum(ts >= et_midnight(now) and
                   (st.startswith(stage[:-1]) if stage.endswith("*") else st == stage)
                   for ts, st in self.rows)


def engine(saved, clock, gem=True, limit=3):
    s = replace(settings(), btc=BtcSettings(reads_daily=limit), repos=RepoSettings(reads_daily=limit))
    llm, *_ = make([], gemini=_gem(ANSWER) if gem else None, s=s)
    old = llm
    llm = L.TieredLLM(settings=lambda: s, gemini=old.gemini, record=saved.save, clock=clock,
                      monotonic=lambda: clock().timestamp(), calls_reader=saved.count)
    return llm


async def read(llm, kind):
    if kind == "btc":
        return (await llm.btc_json("sys", "user", B.SCHEMA))[2]
    return (await llm.repo_json("sys", "user", R.VERDICT_SCHEMA, stage="repo_verdict", main=True))[2]


def left(llm, kind):
    return getattr(llm, f"{kind}_calls_left")()


SPENT = {"btc": L.BTC_SPENT, "repo": L.REPO_SPENT}


@pytest.mark.parametrize("kind", KINDS)
async def test_a_restart_goes_on_counting_and_the_next_day_is_full_again(kind):
    clock = Clock(NOW)
    saved = Saved(NOW)
    a = engine(saved, clock)
    assert await read(a, kind) is None and await read(a, kind) is None and left(a, kind) == 1
    b = engine(saved, clock)                                       # the engine restarts
    assert left(b, kind) is None                                   # not known is not "3"
    assert await read(b, kind) is None and left(b, kind) == 0
    assert await read(b, kind) == SPENT[kind]
    c = engine(saved, clock)                                       # and again
    assert await read(c, kind) == SPENT[kind] and len(saved.rows) == 3
    clock.t += timedelta(days=1)
    assert left(c, kind) == 3 and saved.asked == 3                 # no look-up needed
    d = engine(saved, clock)                                       # yesterday's do not count
    assert await read(d, kind) is None and left(d, kind) == 2


@pytest.mark.parametrize("kind", KINDS)
async def test_an_unknown_count_reads_nothing_and_is_tried_again(kind):
    clock = Clock(NOW)
    saved = Saved(NOW)
    saved.fail = True
    llm = engine(saved, clock)
    assert await read(llm, kind) == L.READS_UNKNOWN and await read(llm, kind) == L.READS_UNKNOWN
    assert saved.asked == 1 and not saved.rows and left(llm, kind) is None
    clock.t += timedelta(days=1)                                   # a new day does not make it known
    assert left(llm, kind) is None
    saved.fail = False
    assert await read(llm, kind) is None and left(llm, kind) == 2


async def test_callers_at_once_share_one_look_up_and_the_limit_holds():
    clock = Clock(NOW)
    saved = Saved(NOW, [(NOW, "listen_btc"), (NOW, "listen_verdict"), (NOW, "repo_scan")])
    llm = engine(saved, clock)
    errs = await asyncio.gather(*(read(llm, "btc") for _ in range(5)))
    assert errs.count(None) == 2 and errs.count(L.BTC_SPENT) == 3 and saved.asked == 1


async def test_a_read_that_was_not_sent_is_given_back_only_to_its_own_day():
    clock = Clock(NOW)
    llm = engine(Saved(NOW), clock, gem=False)
    assert await read(llm, "btc") == "no llm" and left(llm, "btc") == 3
    a = L.Allowance()
    day = a.take(NOW)
    assert a.left(3, NOW + timedelta(days=1)) == 3
    a.give_back(day)
    assert a.left(3, NOW + timedelta(days=1)) == 3


async def test_the_bitcoin_page_says_so():
    m = Model()
    m.known = False
    b = listener(Clock(NOW), threads=[thread()], model=m)
    await b.check_forums()
    assert m.calls == 0 and b.health()["reads_left"] is None
    assert "could not be looked up" in b.health()["waiting"]
    b.forums.t = []                                                # no thread: none "is waiting"
    await b.check_forums()
    assert b.health()["waiting"] == "" and b.health()["reads_left"] is None
    b.forums.t = [thread()]
    m.known = True
    await b.check_forums()
    assert m.calls == 1 and b.health()["waiting"] == "" and b.health()["reads_left"] == 9
    assert L.READS_UNKNOWN in W.HOLDS                              # the repo watch waits too


async def test_the_store_counts_rows_and_says_when_it_cannot():
    asked = {}

    class C:
        rows = [{"id": 1}, {"id": 2}]

        async def select_many(self, table, **kw):
            asked.update(kw, table=table)
            return self.rows

    c = C()
    since = datetime(2026, 12, 31, 5, tzinfo=timezone.utc)
    assert await ListenStore(c).calls_since(since, "listen_btc") == 2
    assert asked["table"] == "pa_llm_calls" and asked["filters"] == {
        "stage": "like.listen_btc", "ts": "gte.2026-12-31T05:00:00+00:00"}
    c.rows = None
    assert await ListenStore(c).calls_since(since, "repo_*") is None
