"""Fakes for the tape / options / analyst / grading tests (team C)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import Bar
from app.path_a.listen.models import RawItem, Step, StoryLine, Verdict
from app.path_a.listen.ports import OptionLeg, OptionSnap, WhyResult

ET = ZoneInfo("America/New_York")


def et(y, mo, d, h, mi=0, s=0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=ET)


class Clock:
    """A settable clock; ``sleep`` advances it and yields to the loop."""

    def __init__(self, t: datetime):
        self.t = t
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.t.astimezone(timezone.utc)

    async def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t = self.t + timedelta(seconds=max(0.0, s))
        await asyncio.sleep(0)


def bars_flat(start: datetime, n: int, px: float = 100.0, vol: int = 1000) -> list[Bar]:
    return [Bar(ts=start + timedelta(minutes=i), open=px, high=px, low=px, close=px, volume=vol)
            for i in range(n)]


def bar(ts: datetime, close: float, vol: int, *, open_: Optional[float] = None,
        high: Optional[float] = None, low: Optional[float] = None) -> Bar:
    o = close if open_ is None else open_
    return Bar(ts=ts, open=o, high=max(o, close) if high is None else high,
               low=min(o, close) if low is None else low, close=close, volume=vol)


class FakeTape:
    def __init__(self, bars: Optional[dict[str, list[Bar]]] = None):
        self._bars = bars or {}

    def set(self, ticker: str, bars: list[Bar]) -> None:
        self._bars[ticker] = bars

    def bars(self, ticker: str) -> Sequence[Bar]:
        return list(self._bars.get(ticker, []))

    def last_price(self, ticker: str) -> Optional[float]:
        b = self._bars.get(ticker)
        return b[-1].close if b else None

    def health(self) -> dict:
        return {"state": "up"}


def snap(ticker: str, at: datetime, spot: float, *, call_mid: float = 2.0, put_mid: float = 2.0,
         call_vol: int = 100, put_vol: int = 100, exp: str = "2026-12-24") -> OptionSnap:
    ks = (spot - 2, spot - 1, spot + 1, spot + 2)
    calls = tuple(OptionLeg(k, call_mid - 0.05, call_mid + 0.05, call_vol, f"C{k}") for k in ks)
    puts = tuple(OptionLeg(k, put_mid - 0.05, put_mid + 0.05, put_vol, f"P{k}") for k in ks)
    return OptionSnap(ticker, at, spot, exp, calls, puts)


class FakeOptions:
    def __init__(self):
        self.baselines: dict[str, list[OptionSnap]] = {}
        self.next: list[Optional[OptionSnap]] = []
        self.snap_calls = 0

    def baseline(self, ticker: str, before: datetime) -> Optional[OptionSnap]:
        for s in reversed(self.baselines.get(ticker, [])):
            if s.at < before:
                return s
        return None

    async def snapshot(self, ticker: str) -> Optional[OptionSnap]:
        self.snap_calls += 1
        # the last scripted snapshot repeats (the confirm loop reads on every pass)
        if len(self.next) > 1:
            return self.next.pop(0)
        return self.next[0] if self.next else None

    def health(self) -> dict:
        return {"state": "up"}


def verdict(direction="up", *, relevant=True, is_new=True, sentiment=0.8, materiality=0.8,
            gist="Company wins big contract", tier="free") -> Verdict:
    return Verdict(relevant=relevant, is_new=is_new, direction=direction, sentiment=sentiment,
                   materiality=materiality, gist=gist, tier=tier)


class FakeLLM:
    one_read = True          # False: the two reads kept for a setup without Gemini

    def __init__(self, judge: Optional[Verdict] = None, final: Optional[Verdict] = None,
                 why: Optional[Verdict] = None, *, raise_judge: bool = False):
        self.j, self.v, self.w = judge, final, why
        self.raise_judge = raise_judge
        self.calls: list[str] = []
        self.story_seen: list[list[StoryLine]] = []

    async def judge(self, ticker, company, item, story, now):
        self.calls.append("judge")
        self.story_seen.append(list(story))
        if self.raise_judge:
            raise RuntimeError("boom")
        ok = self.j is not None
        return self.j, Step("judge", ok, "ok" if ok else "llm failed", now, cost_usd=0.0)

    async def verdict(self, ticker, company, item, story, related, now):
        self.calls.append("verdict")
        if not self.one_read:                     # the paid re-read (no Gemini)
            ok = self.v is not None
            return self.v, Step("verdict", ok, "ok" if ok else "llm failed", now,
                                cost_usd=0.002)
        # the ONE read (2026-12-24): ``final`` if a test gave one, else the first value
        self.story_seen.append(list(story))
        if self.raise_judge:
            raise RuntimeError("boom")
        v = self.v if self.v is not None else self.j
        ok = v is not None
        return v, Step("verdict", ok, "ok" if ok else "llm failed", now, cost_usd=0.002)

    async def why(self, ticker, company, move_desc, since, now):
        self.calls.append("why")
        return WhyResult(self.w, Step("verdict", self.w is not None,
                                      "searched" if self.w else "no reason found", now,
                                      cost_usd=0.01),
                         [{"url": "https://example.com/x"}] if self.w else [])

    def health(self) -> dict:
        return {}


class FakeStore:
    def __init__(self):
        self.saved: list[dict] = []

    async def save_item(self, f) -> bool:
        from app.path_a.listen.models import item_row
        self.saved.append(item_row(f))
        return True


def news(headline: str, heard: datetime, *, published: Optional[datetime] = None,
         platform: str = "benzinga", key: Optional[str] = None,
         meta: Optional[dict] = None) -> RawItem:
    # Distinct items get distinct keys (listeners never reuse one); the analyst
    # ids items by (ticker, platform, key) and skips one it already has.
    key = key or f"k-{abs(hash((headline, heard, published))) % 10**9}"
    return RawItem(platform=platform, item_key=key, headline=headline,
                   heard_at=heard.astimezone(timezone.utc),
                   published_at=published.astimezone(timezone.utc) if published else None,
                   symbols=("TSLA",), meta=meta or {})


Factory = Callable[..., object]
