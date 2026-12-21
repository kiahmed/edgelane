"""Run Simmer's loops in exactly one process per environment (migration 0054).

`simmer_loop` owns the regular sweep, Path B's overnight loop and live trading,
which places REAL orders. Two processes running it at once could both send the
same live exit. Simmer's own locks are per process, and EDGELANE_ROLE defaults
to `all`, so a manual `docker compose up`, a restart policy or a local
`make run` against the production config could start a second copy.

This keeps ONE Supabase lease ("simmer", every environment): only the holder
runs `simmer_loop`; any other process stands by and takes over only after the
holder's lease has expired. The holder renews every RENEW_SEC. If it cannot
renew for STOP_AFTER_SEC — shorter than the TTL — it stops its loop first, so
the old holder is always down before a new one can start. Same rules as the
Torque stop guardian's lease (0025). Fails closed: no Supabase, no Simmer loops
(the DB-held setup already required Supabase). Never gives up: it retries every
RENEW_SEC and restarts simmer_loop as soon as it holds the lease again — after
an outage, a lost lease, or simmer_loop crashing — with no container restart.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
import time
import uuid
from typing import Any, Awaitable, Callable

from . import supabase_admin
from .logsetup import txn

log = logging.getLogger("edgelane.simmer.runner")

TTL_SEC = 90.0
RENEW_SEC = 20.0
STOP_AFTER_SEC = 50.0           # < TTL_SEC: stop before anyone else may take over

LEASE_HOLDER = re.sub(r"[^A-Za-z0-9_-]", "-",
                      f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}")
STATUS: dict[str, Any] = {"lease": None, "name": None, "holder": LEASE_HOLDER, "since": None,
                          "missing_table": False}


LEASE_NAME = "simmer"


def lease_name(settings) -> str:
    """ONE lease for every environment. DEVMODE uses the same Supabase project,
    and live_loop acts on the same simmer_live_* rows with each user's own broker
    token whatever DEVMODE says — so a sandbox process must stand by while
    production runs, never run beside it."""
    return LEASE_NAME


TEARDOWN_SEC = 15.0             # stop_after + TEARDOWN_SEC < TTL_SEC
_HELD_UNTIL = {"t": 0.0, "clock": time.monotonic}


def may_act() -> bool:
    """True while this process provably holds the lease (its last good renew
    started < stop_after ago). Broker-send paths can check it right before a
    send, as a second line behind the runner cancelling simmer_loop."""
    return _HELD_UNTIL["clock"]() < _HELD_UNTIL["t"]


async def run_with_lease(start_loop: Callable[[], Awaitable[None]], settings, *,
                         ttl: float = TTL_SEC, renew: float = RENEW_SEC,
                         stop_after: float = STOP_AFTER_SEC,
                         sleep=asyncio.sleep, clock=time.monotonic,
                         acquire=None, release=None, holder: str | None = None) -> None:
    """Safety: the server sets expiry = (its now at the call) + ttl, and that
    moment is after `started`, so the lease cannot expire before started + ttl.
    The loop stops by started + stop_after (< ttl): every wait — the lease call
    and the sleep — is cut to the stop deadline, so a stalled call or a slow
    pass can't carry a stale holder past it."""
    name = lease_name(settings)
    holder = holder or LEASE_HOLDER
    acquire = acquire or supabase_admin.acquire_simmer_lease
    STATUS.update(name=name)
    task: asyncio.Task | None = None
    stuck: asyncio.Task | None = None     # a cancelled loop whose teardown overran
    last_ok: float | None = None          # clock() taken BEFORE the last successful call

    def left() -> float | None:
        return None if (task is None or last_ok is None) else last_ok + stop_after - clock()

    async def stop(reason: str) -> None:
        nonlocal task, stuck
        _HELD_UNTIL["t"] = 0.0
        if not await _cancel(task):
            # Keep it: no new loop starts in this process until it is really gone.
            log.error("simmer_loop did not stop within %ss of losing the lease", TEARDOWN_SEC)
            stuck = task
        task = None
        _drop_provider()
        STATUS.update(lease="standby", since=time.time())
        txn("simmer stood down", lease=name, holder=holder, reason=reason)

    try:
        while True:
            if task is not None and task.done():
                # simmer_loop ended on its own (a crash): restart it on this pass
                # if we still hold the lease, instead of leaving Simmer down.
                exc = None if task.cancelled() else task.exception()
                log.error("simmer_loop exited (%r) — restarting under the lease", exc)
                task = None
                _drop_provider()
            if stuck is not None and stuck.done():
                stuck = None
            started = clock()
            budget = left()
            try:
                ok = await asyncio.wait_for(acquire(name, holder, ttl),
                                            timeout=renew if budget is None else max(0.01, min(renew, budget)))
            except (asyncio.TimeoutError, Exception):
                ok = False
            ok = ok is True
            STATUS["missing_table"] = bool(supabase_admin.SIMMER_LEASE.get("missing")) if acquire is supabase_admin.acquire_simmer_lease else False
            if ok:
                last_ok = started
                _HELD_UNTIL.update(t=started + stop_after, clock=clock)
                if task is None and stuck is None:
                    task = asyncio.create_task(start_loop(), name="edgelane.simmer_loop")
                    STATUS.update(lease="held", since=time.time())
                    txn("simmer lease taken", lease=name, holder=holder)
            elif task is not None and (left() or 0) <= 0:
                await stop("lease not renewed (another process holds it, or Supabase is unreachable)")
            elif task is None and STATUS.get("lease") != "standby":
                STATUS.update(lease="standby", since=time.time())
                txn("simmer standing by", lease=name, holder=holder,
                    reason="another process holds the Simmer lease (or Supabase is unreachable)")
            budget = left()
            if budget is not None and budget <= 0:
                await stop("lease not renewed in time")
                budget = None
            await sleep(renew if budget is None else max(0.0, min(renew, budget)))
    finally:
        # Clean shutdown (deploy/restart): stop the loop, then hand the lease
        # back so the next process takes over at once, not after the TTL.
        _HELD_UNTIL["t"] = 0.0
        held = task is not None
        clean = stuck is None or stuck.done()
        if held:
            clean = await _cancel(task) and clean
        # Hand back only if nothing of ours can still act (a loop whose teardown
        # overran may have a thread mid broker call): otherwise let the TTL run out.
        if clean and (held or last_ok is not None):
            release = release or supabase_admin.release_simmer_lease
            try:
                await asyncio.wait_for(release(name, holder), timeout=5)
            except (asyncio.TimeoutError, Exception):
                pass


async def _cancel(task: asyncio.Task) -> bool:
    """Cancel simmer_loop and wait for its teardown, at most TEARDOWN_SEC."""
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=TEARDOWN_SEC)
    if done:
        try:
            task.result()
        except (asyncio.CancelledError, Exception):
            pass
    return bool(done)


def _drop_provider() -> None:
    """simmer_loop's teardown closes the sweep's data provider; routes must not
    keep using the closed one while this process stands by (they fall back)."""
    try:
        from .simmer_watcher import state
        state.provider = None
    except Exception:
        pass


def public_status() -> dict:
    """For /status (public): no holder/host names."""
    return {"lease": STATUS.get("lease"), "missing_table": bool(STATUS.get("missing_table"))}
