"""Shared fakes for the listener tests (no network, no real sleeps)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace


T0 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, t: datetime = T0):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


class Mono:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Sleeps:
    """Records sleep durations and the listener's health at each sleep; cancels the
    run after ``stop_after`` sleeps."""

    def __init__(self, stop_after: int = 1, listener=None, on_sleep=None):
        self.stop_after = stop_after
        self.calls: list[float] = []
        self.states: list[tuple[str, str]] = []
        self.listener = listener
        self.on_sleep = on_sleep

    async def __call__(self, s: float) -> None:
        self.calls.append(s)
        if self.listener is not None:
            h = self.listener.health()
            self.states.append((h["state"], h["detail"]))
        if self.on_sleep is not None:
            self.on_sleep(len(self.calls))
        if len(self.calls) >= self.stop_after:
            raise asyncio.CancelledError()


def settings(**kw) -> SimpleNamespace:
    base = dict(alpaca_key_id="", alpaca_secret_key="", x_bearer_token="", x_api_key="",
                x_api_secret="", sec_contact_email="", support_email="", contact_from_email="")
    base.update(kw)
    return SimpleNamespace(**base)


class Collector:
    def __init__(self):
        self.items = []

    async def __call__(self, item) -> None:
        self.items.append(item)


async def run_until_cancelled(listener, emit) -> None:
    try:
        await listener.run(emit)
    except asyncio.CancelledError:
        pass
