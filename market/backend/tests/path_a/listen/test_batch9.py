"""Review batch 9 MED 2: the news paper trades' exits outlive listening. The service
runs the trader's exits loop whenever it holds the lease — a switch-off, an early
``listen_end`` or the window's end stop NEW entries only; SL / TP and the 15:55 flatten
keep firing. Lease lost → the loop stops; the new holder re-reads the ledger."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta

from app.path_a.listen.service import EXITS_KEY
from app.path_a.paper import PaperAccount
from tests.path_a.listen.fakes_analyst import Clock, et
from tests.path_a.listen.test_batch7 import ON, make_svc, tick
from tests.path_a.listen.test_paper_stage2 import trader


async def _setup(start=et(2026, 12, 22, 10, 30), settings=ON):
    clock = Clock(start)
    tr, book, q, _ = trader(users=("u1",), clock=clock)
    tr.d.sleep = lambda s: asyncio.sleep(0)          # the loop marks every tick; time is ours
    res = await tr.book("NVDA", "up", confidence=0.8)  # entry 2.50: SL 25 % / TP 40 %
    assert res["booked"] == 1
    svc, state, _, _ = make_svc(clock, settings=settings)
    svc.parts.trader = tr
    return svc, state, tr, book, q, clock


async def _stop(svc):
    await svc.shutdown()


async def test_switch_off_at_1100_the_stop_still_fires_at_1120():
    svc, state, tr, book, q, clock = await _setup()
    q.q["NVDAC99"] = (2.45, 2.55)
    await svc.step()
    await tick()
    assert svc.active and EXITS_KEY in svc._tasks
    clock.t = et(2026, 12, 22, 11, 0)
    state.settings = replace(ON, enabled=False)       # the listeners switched off
    state.mono += 1.0
    await svc.step()
    await tick()
    assert not svc.active
    assert EXITS_KEY in svc._tasks and not svc._tasks[EXITS_KEY].done()
    assert not book.closed                            # nothing closed by the switch-off
    clock.t = et(2026, 12, 22, 11, 20)
    q.q["NVDAC99"] = (1.80, 1.90)                     # −28 %: the 25 % stop
    await tick(20)
    assert [c[2] for c in book.closed] == ["stop"]
    await _stop(svc)


async def test_listen_end_1400_the_target_still_fires_at_1430():
    svc, state, tr, book, q, clock = await _setup(settings=replace(ON, listen_end="14:00"))
    q.q["NVDAC99"] = (2.45, 2.55)
    await svc.step()
    await tick()
    clock.t = et(2026, 12, 22, 14, 30)
    await svc.step()
    await tick()
    assert not svc.window_open and not svc.active
    assert EXITS_KEY in svc._tasks and not svc._tasks[EXITS_KEY].done()
    q.q["NVDAC99"] = (3.60, 3.70)                     # +44 %: the 40 % target
    await tick(20)
    assert [c[2] for c in book.closed] == ["target"]
    await _stop(svc)


async def test_the_1555_flatten_always_happens_even_with_listening_off():
    svc, state, tr, book, q, clock = await _setup(settings=replace(ON, enabled=False))
    q.q["NVDAC99"] = (2.45, 2.55)
    await svc.step()
    await tick()
    assert not svc.active and EXITS_KEY in svc._tasks
    clock.t = et(2026, 12, 22, 15, 55)
    await tick(20)
    assert [c[2] for c in book.closed] == ["close"] and not tr.d.paper.open_trades()
    await _stop(svc)


async def test_lease_loss_stops_the_exits_and_the_new_holder_reloads_the_ledger():
    svc, state, tr, book, q, clock = await _setup()
    loads = []
    real = tr.d.paper.load

    async def spy(replace_open=False):
        loads.append(replace_open)
        return await real(replace_open=replace_open)
    tr.d.paper.load = spy
    await svc.step()
    await tick()
    assert loads == [True]                            # the loop starts from the ledger
    state.held = False
    await svc.step()
    await tick()
    assert EXITS_KEY not in svc._tasks                # two holders never mark at once
    state.held = True
    await svc.step()
    await tick()
    assert EXITS_KEY in svc._tasks and loads == [True, True]
    await _stop(svc)


class _Ledger:
    def __init__(self, rows):
        self.rows = rows

    async def open_paper_trades(self, key):
        return self.rows

    async def load_open_paper_trades(self, key):
        return list(self.rows or [])

    async def upsert_paper_trade(self, row):
        return True


async def test_fresh_reload_replaces_the_open_set_but_a_failed_read_keeps_memory():
    tr, book, q, clock = trader(users=("u1",))
    await tr.book("NVDA", "up", confidence=0.8)
    acct: PaperAccount = tr.d.paper
    (t,) = acct.open_trades()
    row = t.to_row()
    acct.store = _Ledger(None)                        # the read failed: keep memory
    await acct.load(replace_open=True)
    assert [x.trade_id for x in acct.open_trades()] == [t.trade_id]
    acct.store = _Ledger([])                          # another holder closed it
    await acct.load(replace_open=True)
    assert acct.open_trades() == []
    acct.store = _Ledger([row])                       # the ledger says open: restored
    await acct.load(replace_open=True)
    (r,) = acct.open_trades()
    assert r.trade_id == t.trade_id and r.plan.stop_pct == t.plan.stop_pct


# ---- reviewer LOW (batch 9 re-check): a failed ledger read after a restart is retried

async def test_failed_ledger_read_after_restart_is_retried_until_it_succeeds():
    tr, book, q, clock = trader(users=("u1",))
    await tr.book("NVDA", "up", confidence=0.8)
    acct: PaperAccount = tr.d.paper
    (t,) = acct.open_trades()
    row = t.to_row()
    acct.trades.clear()                               # a restart: memory is empty
    acct.store = _Ledger(None)                        # first read fails
    tr._loaded = False
    assert tr.health()["ledger"] == "unread"          # not tried yet: not a fault
    await tr._load(fresh=True)
    assert tr._loaded is False and acct.open_trades() == []
    # review (§18.35 a, MEDIUM): memory is empty, so "open: 0" looked healthy — the
    # failed read is said in the health, and the bar shows it as a fault
    h = tr.health()
    assert (h["ledger"], h["open"], h["unsaved"]) == ("failed", 0, 0)
    from app.path_a.listen.service import ListenService
    assert ListenService._bar_series("test ledger", tr, True) == \
        "the test ledger's stored trades could not be read"
    acct.store = _Ledger([row])                       # next pass: the read works
    await tr.mark()
    assert tr._loaded is True and tr.health()["ledger"] == "ok"
    assert ListenService._bar_series("test ledger", tr, True) is None
    assert [x.trade_id for x in acct.open_trades()] == [t.trade_id]
    # a trade whose ledger save keeps failing is in memory only: missing from the count
    acct._unsaved.add(t.trade_id)
    assert tr.health()["unsaved"] == 1
    assert ListenService._bar_series("test ledger", tr, True) == \
        "the test ledger has 1 trade it could not save: missing from the count"
