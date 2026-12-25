"""The seams between the listener parts (spec §18). Protocols + one data shape.

The analyst codes against these, never against a concrete client, so every part
tests with a fake. Implementations:

    JudgeLLM       llm.TieredLLM          (OpenRouter free/paid, Gemini fallback, grounded why)
    TapeSource     listeners/tape.TapePoller (Tradier 1-min bars; also a Listener)
    OptionsSource  market.OptionsWatch    (Tradier chain snapshots, pre-news baseline)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Protocol, Sequence

from app.path_a.contracts import Bar
from app.path_a.listen.models import RawItem, Step, StoryLine, Verdict


@dataclass(frozen=True)
class OptionLeg:
    strike: float
    bid: float
    ask: float
    volume: int
    symbol: str = ""
    open_interest: int = 0              # Stage 2 entry filter (volume or OI > 0)

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0


@dataclass(frozen=True)
class OptionSnap:
    """Near-the-money calls and puts of one expiration at one moment."""
    ticker: str
    at: datetime
    spot: float
    expiration: str
    calls: tuple[OptionLeg, ...] = ()
    puts: tuple[OptionLeg, ...] = ()


@dataclass
class WhyResult:
    """A grounded "why did it move?" answer for a tape-only item."""
    verdict: Optional[Verdict]
    step: Step
    sources: list[dict] = field(default_factory=list)   # {"url","publisher","published_at","quote"}


class JudgeLLM(Protocol):
    async def judge(self, ticker: str, company: str, item: RawItem,
                    story: Sequence[StoryLine], now: datetime) -> tuple[Optional[Verdict], Step]:
        """Free tier: relevant? new vs the story? direction, sentiment, materiality.
        Never raises; a failure is a Step with ok=False and verdict None."""

    async def verdict(self, ticker: str, company: str, item: RawItem,
                      story: Sequence[StoryLine], related: Sequence[RawItem],
                      now: datetime) -> tuple[Optional[Verdict], Step]:
        """The ONE read of a news item when ``one_read`` is true (the default; with
        Gemini): the item weighed against the story and the related items heard for
        this ticker today. With ``one_read`` False it is the paid re-read of the items
        ``judge`` passed. Never raises."""

    async def why(self, ticker: str, company: str, move_desc: str, since: datetime,
                  now: datetime) -> WhyResult:
        """Grounded web search: is there a dated, fresh reason for this move? Never raises."""

    def health(self) -> dict: ...


class TapeSource(Protocol):
    def bars(self, ticker: str) -> Sequence[Bar]:
        """Today's 1-min bars for ``ticker`` (ET session 04:00–20:00), oldest first."""

    def last_price(self, ticker: str) -> Optional[float]: ...

    def health(self) -> dict: ...


class OptionsSource(Protocol):
    async def snapshot(self, ticker: str) -> Optional[OptionSnap]:
        """A fresh near-the-money snapshot now (None = unavailable / quiet window)."""

    def baseline(self, ticker: str, before: datetime) -> Optional[OptionSnap]:
        """The latest periodic snapshot taken before ``before`` (the pre-news baseline)."""

    def health(self) -> dict: ...
