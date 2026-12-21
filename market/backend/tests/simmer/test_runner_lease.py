"""Simmer single-runner lease (app/simmer_runner.py, migration 0054).

Two processes must never run simmer_loop (live orders) at the same time: the
holder runs it, others stand by, and a new holder starts only after the old one
has stopped. Simulated with a fake lease store and a shared fake clock; each
`tick` advances the clock by one renew interval and lets every runner do a pass.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app import simmer_runner as r

TTL, RENEW, STOP_AFTER = 90.0, 20.0, 50.0


class Store:
    """Fake simmer_runner_lease, same rules as supabase_admin._acquire_lease."""
    def __init__(self):
        self.t = 0.0
        self.row = None                       # (holder, expires_at)
        self.down: set[str] = set()           # holders whose Supabase calls fail
        self.crashed: set[str] = set()

    async def acquire(self, name, holder, ttl):
        if holder in self.down:
            return False
        if self.row is None or self.row[0] == holder or self.row[1] < self.t:
            self.row = (holder, self.t + ttl)
            return True
        return False

    async def release(self, name, holder):
        if holder in self.crashed:              # a hard crash never releases
            return False
        if self.row and self.row[0] == holder:
            self.row = None
        return True


async def _no_release(name, holder):
    return True


class Harness:
    def __init__(self):
        self.store = Store()
        self.running: dict[str, bool] = {}
        self.gates: dict[str, asyncio.Event] = {}
        self.tasks: list[asyncio.Task] = []
        self.overlap = False

    def start(self, holder: str, settings=None):
        self.running[holder] = False
        gate = self.gates[holder] = asyncio.Event()

        async def loop():
            self.running[holder] = True
            if sum(self.running.values()) > 1:
                self.overlap = True
            try:
                await asyncio.Event().wait()
            finally:
                self.running[holder] = False

        async def sleep(_):
            gate.clear()
            await gate.wait()

        self.tasks.append(asyncio.create_task(r.run_with_lease(
            loop, settings or SimpleNamespace(devmode=False, tradier_env="production"),
            ttl=TTL, renew=RENEW, stop_after=STOP_AFTER, sleep=sleep,
            clock=lambda: self.store.t, acquire=self.store.acquire,
            release=self.store.release, holder=holder)))

    async def settle(self):
        for _ in range(20):
            await asyncio.sleep(0)

    async def tick(self, seconds=RENEW):
        self.store.t += seconds
        for g in self.gates.values():
            g.set()
        await self.settle()

    async def close(self):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


@pytest.fixture
async def h():
    hh = Harness()
    yield hh
    await hh.close()


async def test_the_holder_runs_simmer(h):
    h.start("A"); await h.settle()
    assert h.running == {"A": True}
    assert r.STATUS["lease"] == "held"


async def test_a_second_process_stands_by(h):
    h.start("A"); await h.settle()
    h.start("B"); await h.settle()
    for _ in range(10):
        await h.tick()
    assert h.running == {"A": True, "B": False}
    assert not h.overlap


async def test_holder_that_cannot_renew_stops_before_anyone_takes_over(h):
    h.start("A"); await h.settle()
    h.start("B"); await h.settle()
    h.store.down.add("A")                     # A's Supabase calls fail from now on
    stopped_at = taken_at = None
    for _ in range(12):
        await h.tick()
        if stopped_at is None and not h.running["A"]:
            stopped_at = h.store.t
        if taken_at is None and h.running["B"]:
            taken_at = h.store.t
    assert stopped_at is not None and taken_at is not None
    assert stopped_at < taken_at              # old holder down first
    assert not h.overlap                      # never both at once


async def test_a_crashed_holder_is_taken_over_after_the_ttl(h):
    h.start("A"); await h.settle()
    h.start("B"); await h.settle()
    h.store.crashed.add("A")
    h.tasks[0].cancel(); await h.settle()     # A dies without releasing
    assert h.running["A"] is False
    t0 = h.store.t
    while not h.running["B"]:
        await h.tick()
    assert h.store.t - t0 > TTL - RENEW       # not before A's lease ran out


async def test_a_supabase_outage_stops_simmer_and_it_resumes(h):
    h.start("A"); await h.settle()
    h.store.down.add("A")
    for _ in range(4):
        await h.tick()
    assert h.running["A"] is False            # stopped (fail closed)
    h.store.down.clear()
    await h.tick()
    assert h.running["A"] is True             # back once the lease renews


async def test_no_supabase_means_no_simmer(h):
    h.store.down.add("A")
    h.start("A"); await h.settle()
    for _ in range(3):
        await h.tick()
    assert h.running["A"] is False
    assert r.STATUS["lease"] == "standby"


def test_one_lease_for_every_environment():
    """DEVMODE shares the Supabase project and live_loop's rows: a sandbox
    process must contend for the SAME lease as production."""
    names = {r.lease_name(SimpleNamespace(devmode=d, tradier_env=e))
             for d in (True, False) for e in ("sandbox", "production", "")}
    assert names == {"simmer"}


async def test_a_clean_shutdown_hands_over_at_once(h):
    h.start("A"); await h.settle()
    h.start("B"); await h.settle()
    h.tasks[0].cancel(); await h.settle()      # A shuts down cleanly (deploy)
    assert h.store.row is None                 # released, not left to expire
    await h.tick()
    assert h.running["B"] is True              # next pass, not after the TTL


async def test_may_act_follows_the_lease(h):
    h.start("A"); await h.settle()
    assert r.may_act()
    h.store.down.add("A")
    for _ in range(4):
        await h.tick()
    assert not r.may_act()


def test_stop_comes_before_expiry():
    """The holder's stop deadline plus its bounded teardown end before expiry."""
    assert r.STOP_AFTER_SEC + r.TEARDOWN_SEC < r.TTL_SEC


async def test_simmer_loop_crash_is_restarted(h):
    """simmer_loop dying on its own must not leave Simmer down until a restart."""
    starts = []
    gate = h.gates["A"] = asyncio.Event()

    async def loop():
        starts.append(h.store.t)
        if len(starts) == 1:
            raise RuntimeError("boom")
        await asyncio.Event().wait()

    async def sleep(_):
        gate.clear()
        await gate.wait()

    h.tasks.append(asyncio.create_task(r.run_with_lease(
        loop, SimpleNamespace(devmode=False, tradier_env=""), ttl=TTL, renew=RENEW,
        stop_after=STOP_AFTER, sleep=sleep, clock=lambda: h.store.t,
        acquire=h.store.acquire, release=h.store.release, holder="A")))
    await h.settle()
    await h.tick()
    assert len(starts) == 2                   # restarted on the next pass


async def test_sleeps_are_cut_to_the_stop_deadline():
    """A holder failing to renew must not sleep past its stop deadline."""
    t = {"now": 0.0}
    asked: list[float] = []
    calls = {"n": 0}

    async def acquire(name, holder, ttl):
        calls["n"] += 1
        return calls["n"] == 1                 # only the first call succeeds

    async def sleep(d):
        asked.append(d)
        t["now"] += d
        if len(asked) > 8:
            raise asyncio.CancelledError

    async def loop():
        await asyncio.Event().wait()

    with pytest.raises(asyncio.CancelledError):
        await r.run_with_lease(loop, SimpleNamespace(devmode=False, tradier_env=""), ttl=TTL,
                               renew=RENEW, stop_after=STOP_AFTER, sleep=sleep,
                               clock=lambda: t["now"], acquire=acquire, release=_no_release, holder="A")
    # 20 + 20 + 10 reaches the 50 s stop exactly, then standby sleeps resume at 20
    assert asked[:3] == [20.0, 20.0, 10.0]
    assert r.STATUS["lease"] == "standby"


async def test_a_hung_lease_call_cannot_carry_the_holder_past_its_deadline():
    """Real time: the lease call hangs forever after the first success; the loop
    must still be stopped by ~stop_after, well before the TTL."""
    import time as _t
    running = {"v": False}
    calls = {"n": 0}

    async def acquire(name, holder, ttl):
        calls["n"] += 1
        if calls["n"] == 1:
            return True
        await asyncio.Event().wait()           # Supabase stalls

    async def loop():
        running["v"] = True
        try:
            await asyncio.Event().wait()
        finally:
            running["v"] = False

    t0 = _t.monotonic()
    task = asyncio.create_task(r.run_with_lease(
        loop, SimpleNamespace(devmode=False, tradier_env=""), ttl=3.0, renew=0.05,
        stop_after=0.2, acquire=acquire, release=_no_release, holder="A"))
    await asyncio.sleep(0.02)
    assert running["v"]
    while running["v"] and _t.monotonic() - t0 < 3.0:
        await asyncio.sleep(0.01)
    stopped = _t.monotonic() - t0
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    # The property: stopped well before the 3 s TTL (stop_after 0.2 s; wide
    # slack so a loaded CI box can't make this flaky).
    assert not running["v"] and stopped < 1.5


async def test_standing_down_drops_the_closed_provider(h):
    from app.simmer_watcher import state
    h.start("A"); await h.settle()
    state.provider = object()                  # what simmer_loop would have set
    h.store.down.add("A")
    for _ in range(4):
        await h.tick()
    assert h.running["A"] is False and state.provider is None


class _Resp:
    def __init__(self, code, body, text=""):
        self.status_code, self._b, self.text = code, body, text

    def json(self):
        return self._b


def _fake_client(resp):
    class C:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k): return resp
    return C


@pytest.mark.parametrize("resp,expect,missing", [
    (_Resp(200, True), True, False),
    (_Resp(200, False), False, False),
    (_Resp(200, "yes"), False, False),          # anything but JSON true → not held
    (_Resp(404, {"message": "Could not find the function public.simmer_take_lease"},
           "Could not find the function public.simmer_take_lease"), False, True),
    (_Resp(500, None, "boom"), False, False),
])
async def test_rpc_result_is_always_a_strict_bool(monkeypatch, resp, expect, missing):
    from app import supabase_admin as sa
    monkeypatch.setattr(sa, "get_settings", lambda: SimpleNamespace(
        supabase_url="https://x.supabase.co", supabase_service_key="k"))
    monkeypatch.setattr(sa.httpx, "AsyncClient", _fake_client(resp))
    sa.SIMMER_LEASE["missing"] = False
    got = await sa.acquire_simmer_lease("simmer", "A", 90)
    assert got is expect and sa.SIMMER_LEASE["missing"] is missing
    sa.SIMMER_LEASE["missing"] = False


def test_the_migration_judges_expiry_by_the_database_clock():
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[4] / "supabase/migrations/0054_simmer_runner_lease.sql").read_text()
    body = sql[sql.index("create or replace function public.simmer_take_lease"):]
    assert "l.expires_at < now()" in body and "now() + make_interval" in body
    assert "grant execute on function public.simmer_take_lease" in body


async def test_a_stuck_loop_blocks_a_second_loop_and_keeps_the_lease(monkeypatch):
    """Teardown overruns: no second simmer_loop in this process, and the lease
    is not handed back on shutdown while the stuck one may still act."""
    monkeypatch.setattr(r, "TEARDOWN_SEC", 0.05)
    t = {"now": 0.0}
    calls = {"n": 0}
    starts = []
    released = []
    gate = asyncio.Event()

    async def acquire(name, holder, ttl):
        calls["n"] += 1
        return calls["n"] not in (2, 3, 4)       # lose it for 3 passes, then regain

    async def release(name, holder):
        released.append(holder)

    async def loop():
        starts.append(t["now"])
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await gate.wait()                     # teardown hangs until the gate opens

    async def sleep(d):
        t["now"] += 20.0
        await asyncio.sleep(0)

    runner = asyncio.create_task(r.run_with_lease(
        loop, SimpleNamespace(devmode=False, tradier_env=""), ttl=TTL, renew=RENEW,
        stop_after=STOP_AFTER, sleep=sleep, clock=lambda: t["now"],
        acquire=acquire, release=release, holder="A"))
    for _ in range(40):
        await asyncio.sleep(0.01)
    assert len(starts) == 1                       # lease regained, but no second loop
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)
    assert released == []                         # stuck loop → no hand-back
    gate.set()
    await asyncio.sleep(0)
