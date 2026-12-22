"""One Tradier budget for every listener call (review batch 4, MED 3).

The tape poller, the options baselines, the options-first ear, the confirm reads, the
desk's symbol checks and the company-name reads all share the backend's Tradier token
with Matrix and Path B. ``BudgetedClient`` wraps the client they are given, so every
coroutine call takes a token from one ``TradierBudget`` first:

- a token bucket of ``tradier_calls_per_min`` (default 45/min, a setting), refilled
  continuously, capacity one minute's worth;
- priorities (a context variable, set by the caller — ``priority("flow")``):
  ``core`` (tape, confirms, symbol checks, names, the calendar) waits for a token and
  is never skipped; ``baseline`` (periodic option baselines) is skipped when less
  than a quarter of the bucket is left; ``flow`` (the options-first ear) is skipped
  below half — so under contention the listeners degrade flow first, then
  baselines, never the confirms;
- Matrix wins contention: when Tradier's last ``X-Ratelimit-Available`` (captured by
  ``tradier_client`` on every response) is low, ``flow`` and ``baseline`` calls skip
  and ``core`` calls pause briefly first;
- a 429 anywhere backs ALL listener calls off (retry-after, at least ``MIN_BACKOFF_S``):
  low priorities skip, core waits.

A skipped call raises ``BudgetSkipped`` (callers treat it as "no data this time",
not as an error). Never touches Matrix's or Path B's own calls.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time as _time
from collections import deque
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Iterator, Optional

log = logging.getLogger("edgelane.path_a.listen.budget")

PRIORITY: ContextVar[str] = ContextVar("pa_listen_tradier_priority", default="core")
#: low priority → share of the bucket that must remain for it to go ahead
LOW_PRIORITIES: dict[str, float] = {"flow": 0.5, "baseline": 0.25}
MIN_BACKOFF_S = 30.0
HEADER_FRESH_S = 60.0
HEADER_LOW_SHARE = 0.15
HEADER_LOW_MIN = 10
CORE_HEADER_PAUSE_S = 2.0
CORE_MAX_WAIT_S = 120.0
#: "options starved" window: low-priority (baseline / flow) skips in the last 15 min
STARVED_WINDOW_S = 900.0


class BudgetSkipped(Exception):
    """A low-priority Tradier call skipped by the shared budget (not an error)."""


def _rate_state() -> dict:
    try:
        from app.tradier_client import get_rate_limit_state
        return get_rate_limit_state()
    except Exception:                                             # noqa: BLE001
        return {}


@contextlib.contextmanager
def priority(p: str) -> Iterator[None]:
    tok = PRIORITY.set(p)
    try:
        yield
    finally:
        PRIORITY.reset(tok)


def _is_rate_limit(e: BaseException) -> Optional[float]:
    if type(e).__name__ == "TradierRateLimitError" or "429" in str(e):
        try:
            return float(getattr(e, "retry_after_sec", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0
    return None


class TradierBudget:
    def __init__(self, per_min: Callable[[], float] = lambda: 45.0, *,
                 monotonic: Callable[[], float] = _time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 rate_state: Callable[[], dict] = _rate_state,
                 wall: Callable[[], float] = _time.time):
        self._per_min = per_min
        self._mono = monotonic
        self._sleep = sleep
        self._rate_state = rate_state
        self._wall = wall
        self._tokens: Optional[float] = None
        self._at = 0.0
        self.backoff_until = 0.0
        self.taken: dict[str, int] = {}
        self.skipped: dict[str, int] = {}
        self.rate_limited = 0
        self._recent_skips: deque[tuple[float, str]] = deque()

    def _rate(self) -> float:
        try:
            return max(1.0, float(self._per_min()))
        except Exception:                                         # noqa: BLE001
            return 45.0

    def _refill(self) -> tuple[float, float]:
        cap = self._rate()
        now = self._mono()
        if self._tokens is None:
            self._tokens, self._at = cap, now
        self._tokens = min(cap, self._tokens + (now - self._at) * cap / 60.0)
        self._at = now
        return self._tokens, cap

    def header_low(self) -> bool:
        """Tradier's last X-Ratelimit-Available is low (Matrix / Path B busy)."""
        st = self._rate_state() or {}
        try:
            avail = float(st.get("x-ratelimit-available"))
            allowed = float(st.get("x-ratelimit-allowed") or 0)
            seen = float(st.get("observed_at") or 0)
        except (TypeError, ValueError):
            return False
        if self._wall() - seen > HEADER_FRESH_S:
            return False
        return avail < max(HEADER_LOW_MIN, HEADER_LOW_SHARE * allowed)

    def _skip(self, p: str) -> bool:
        self.skipped[p] = self.skipped.get(p, 0) + 1
        if p in LOW_PRIORITIES:
            self._recent_skips.append((self._mono(), p))
        return False

    def skipped_recent(self) -> dict[str, int]:
        """Baseline / flow reads skipped in the last ``STARVED_WINDOW_S``."""
        cut = self._mono() - STARVED_WINDOW_S
        while self._recent_skips and self._recent_skips[0][0] < cut:
            self._recent_skips.popleft()
        out: dict[str, int] = {}
        for _, p in self._recent_skips:
            out[p] = out.get(p, 0) + 1
        return out

    async def take(self, p: Optional[str] = None) -> bool:
        """One token for a ``p`` call (default: the context's priority). → True to go
        ahead, False = skipped (low priority only; core waits, at most
        ``CORE_MAX_WAIT_S``)."""
        p = p or PRIORITY.get()
        low = LOW_PRIORITIES.get(p)
        waited = 0.0
        paused = False
        while True:
            tokens, cap = self._refill()
            now = self._mono()
            if now < self.backoff_until:
                if low is not None:
                    return self._skip(p)
                wait = self.backoff_until - now
            elif low is not None:
                if self.header_low() or tokens < low * cap + 1.0:
                    return self._skip(p)
                self._tokens = tokens - 1.0
                self.taken[p] = self.taken.get(p, 0) + 1
                return True
            elif not paused and self.header_low():
                paused = True
                wait = CORE_HEADER_PAUSE_S
            elif tokens >= 1.0:
                self._tokens = tokens - 1.0
                self.taken[p] = self.taken.get(p, 0) + 1
                return True
            else:
                wait = (1.0 - tokens) * 60.0 / cap
            if waited >= CORE_MAX_WAIT_S:
                return self._skip(p)
            wait = min(max(wait, 0.05), CORE_MAX_WAIT_S - waited)
            waited += wait
            await self._sleep(wait)

    def report_429(self, retry_after: float = 0.0) -> None:
        self.rate_limited += 1
        self.backoff_until = max(self.backoff_until,
                                 self._mono() + max(float(retry_after or 0.0), MIN_BACKOFF_S))
        log.warning("path_a.listen: Tradier 429 — every listener call backs off")

    def health(self) -> dict:
        tokens, cap = self._refill()
        return {"per_min": cap, "tokens": round(tokens, 1),
                "backoff_s": max(0.0, round(self.backoff_until - self._mono(), 1)),
                "header_low": self.header_low(), "taken": dict(self.taken),
                "skipped": dict(self.skipped), "rate_limited": self.rate_limited,
                # options starved (review MED): the budget shed option baselines or
                # flow reads recently — "strong" tiers then get harder, say so
                "skipped_15m": (recent := self.skipped_recent()),
                "options_starved": bool(recent)}


class BudgetedClient:
    """The Tradier client as the listeners see it: every coroutine method takes a
    budget token first; a 429 backs every listener off. Other attributes pass
    through unchanged."""

    def __init__(self, client: Any, budget: TradierBudget):
        self._client = client
        self.budget = budget

    def __repr__(self) -> str:
        return f"BudgetedClient({type(self._client).__name__})"

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if not inspect.iscoroutinefunction(attr):
            return attr
        budget = self.budget

        async def call(*a: Any, **kw: Any) -> Any:
            p = PRIORITY.get()
            if not await budget.take(p):
                raise BudgetSkipped(f"{name} ({p})")
            try:
                return await attr(*a, **kw)
            except Exception as e:
                ra = _is_rate_limit(e)
                if ra is not None:
                    budget.report_429(ra)
                raise
        call.__name__ = name
        return call
