"""Path A research — the fast "why did it move" call and its backends (spec §5A step 2,
§7.1, §7.3, §7.5, §11, C4, C5, C6).

``explain(ticker, move_desc, window_start, backend)`` → ``contracts.Explanation``:

1. **Grounded note** (call 1) — web-grounded prose with dated sources (EXPLAIN_V1).
2. **Strict extract** (call 2) — the note → a fixed JSON shape (no tools).
3. **Validator** (code) — clamp/rescale novelty & credibility (0–1 / 0–10 / 0–100),
   map free text onto ``EventType``, force a non-empty cause ≤ 12 words.
4. **Date verification** (code, §7.3) — fetch each cited URL politely (3 s, size cap),
   read ``article:published_time`` / JSON-LD ``datePublished`` / ``<time>``; X post
   time from the post id. Outside the window → dropped. Unknown → kept, unverified.
5. **Contradiction rules** — e.g. "nothing found" but cites sources; every cited
   source stale → degrade to nothing-new (listed under ``_reconcile``).

Backends: ``gemini`` (Google Search grounding, default — D1), ``openai`` (web search,
second opinion; refused 09:20–09:45 ET, C4), ``fake`` (deterministic, tests/lab).

Budget (C4, §11, D5): per-call cost + latency on every Explanation; an in-memory daily
cost cap (default $10, resets 04:00 ET) with headroom reserved for breaking news
(probes refused ≥ 70 %, normal ≥ 90 %, breaking up to 100 % — owner/lead 2026-12-20);
a concurrency limit; a 429 back-off that cools the backend off for everyone in Path A.

The request / retry / token-reading pattern is copied from ``simmer_llm`` (C1) with
Path A's own prompts and schema; nothing from Path B is imported. Never raises out of
``explain`` — any failure becomes an Explanation with ``error`` set.
"""
from __future__ import annotations

from collections import deque
import asyncio
import ipaddress
import json
import logging
import random
import re
import socket
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable, Optional, Protocol, Sequence
from urllib.parse import urlparse

import httpx

from .contracts import Direction, EventType, Explanation, NewsItem, Source
from .prompts import (ET, ExplainCtx, gemini_schema, get_prompt, openai_schema, to_et,
                      DEFAULT_EXPLAIN)

log = logging.getLogger("edgelane.path_a.research")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)

# ============================================================== pricing (estimates)

#: USD per 1M tokens (input, output). Thinking tokens bill at the output rate.
#: Estimates for the ledger — confirm against the providers' billing pages (§7.1, §11).
TOKEN_PRICES: dict[str, tuple[float, float]] = {
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.7-flash": (0.75, 3.75),
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-3.5-flash-lite": (0.30, 2.50),   # corrected 2026-12-24 (was 0.10 / 0.40)
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gpt-6-luna": (1.25, 10.0),
}
#: Announced price changes: model → (first day of the new price, new price). Google's
#: price list (read 2026-12-24): 3.8 / 3.6 Flash double on 2027-01-01.
PRICE_CHANGES: dict[str, tuple[date, tuple[float, float]]] = {
    "gemini-3.8-flash": (date(2027, 1, 1), (1.50, 7.50)),
    "gemini-3.6-flash": (date(2027, 1, 1), (1.50, 7.50)),
}
DEFAULT_TOKEN_PRICE = (1.0, 5.0)          # unknown model → a deliberately high guess


def _today() -> date:
    return datetime.now(timezone.utc).date()


def token_price(model: str, on: Optional[date] = None) -> tuple[float, float]:
    """(input, output) USD per 1M tokens for ``model`` on day ``on`` (default today)."""
    change = PRICE_CHANGES.get(model)
    if change is not None and (on or _today()) >= change[0]:
        return change[1]
    return TOKEN_PRICES.get(model, DEFAULT_TOKEN_PRICE)
GEMINI_SEARCH_USD = 0.014                  # ~$14 / 1,000 grounded queries (§7.1)
OPENAI_SEARCH_USD = 0.010                  # ~$10 / 1,000 web_search calls



@dataclass(frozen=True)
class CallBounds:
    """Caps for ONE explain call (both LLM calls together) → a true cost upper bound.

    ``out_tokens`` are enforced in the request (Gemini ``maxOutputTokens``, OpenAI
    ``max_output_tokens``); OpenAI's search count is enforced (``max_tool_calls``).
    Gemini exposes no search-count or thinking cap for gemini-3, so those two (and
    input tokens, which grounding can grow) are conservative assumptions: a call that
    exceeds any bound is flagged ``cost_overrun`` and logged, and still booked at
    its real cost."""
    in_tokens: int
    out_tokens: int
    think_tokens: int
    searches: int


def upper_bound_usd(model: str, bounds: CallBounds, search_usd: float) -> float:
    pin, pout = token_price(model)
    return round(bounds.in_tokens * pin / 1e6
                 + (bounds.out_tokens + bounds.think_tokens) * pout / 1e6
                 + bounds.searches * search_usd, 6)


def exceeds(bounds: CallBounds, tokens: dict, searches: int) -> bool:
    """Did a call's real usage pass its bounds? (out + think compared together: on
    OpenAI the output cap includes reasoning tokens.)"""
    out_think = float(tokens.get("out") or 0) + float(tokens.get("think") or 0)
    return (float(tokens.get("in") or 0) > bounds.in_tokens
            or out_think > bounds.out_tokens + bounds.think_tokens
            or searches > bounds.searches)


def call_cost_usd(model: str, tokens: dict, *, searches: int = 0,
                  search_usd: float = 0.0) -> float:
    """Dollar cost of one call from its token counts and search count (code, C5)."""
    pin, pout = token_price(model)
    t_in = float(tokens.get("in") or 0)
    t_out = float(tokens.get("out") or 0) + float(tokens.get("think") or 0)
    return round(t_in * pin / 1e6 + t_out * pout / 1e6 + searches * search_usd, 6)


# ============================================================== cost ledger (§11, D5)

Priority = str  # "low" (probes) | "normal" | "breaking" (explain)


@dataclass
class CostPolicy:
    """Daily cap and the per-priority refusal thresholds (fractions of the cap).

    Hard cap (D5): nothing runs past 100 %. Headroom is reserved inside the cap so the
    breaking-news path keeps the last slice (lead, 2026-12-20; §11 wording to follow).
    """
    daily_cap_usd: float = 10.0
    low_frac: float = 0.70
    normal_frac: float = 0.90
    breaking_frac: float = 1.00
    reset_hour_et: int = 4                 # the day resets at 04:00 ET (§11)

    def threshold(self, priority: Priority) -> float:
        frac = {"low": self.low_frac, "normal": self.normal_frac,
                "breaking": self.breaking_frac}.get(priority, self.normal_frac)
        return self.daily_cap_usd * min(frac, 1.0)


class CostLedger:
    """Daily spend for Path A's own budget (C4, §11, D5).

    **Per process and in memory** — a restart forgets the day's spend; persisting it
    (``pa_llm_calls``) comes in P1. Hard under concurrency: ``reserve`` checks and
    books a call's worst-case cost in one synchronous step (no ``await`` in between,
    so two coroutines can't both pass the check), and ``settle`` swaps the
    reservation for the real cost afterwards. asyncio-only; not thread-safe.

    Hard for OpenAI; for Gemini, hard up to the assumed search and thinking caps
    (``CallBounds``). An overrun is booked and blocks further calls, but can exceed
    the cap by one call's overrun. A call that may have been billed at an unknown
    cost (timeout / transport error after sending, unreadable 2xx, crash mid-call)
    is settled at its reserved estimate; only a failure before sending releases it.
    """

    def __init__(self, policy: Optional[CostPolicy] = None):
        self.policy = policy or CostPolicy()
        self._day: Optional[date] = None
        self._spent = 0.0
        self._next = 0
        self._held: dict[int, tuple[date, float]] = {}

    def day_key(self, now: datetime) -> date:
        """The ledger day: ET date of ``now`` shifted back by the reset hour."""
        return (to_et(now) - timedelta(hours=self.policy.reset_hour_et)).date()

    def _roll(self, now: datetime) -> None:
        k = self.day_key(now)
        if k != self._day:
            self._day, self._spent = k, 0.0

    def spent(self, now: datetime) -> float:
        self._roll(now)
        return self._spent

    def held(self, now: datetime) -> float:
        """Today's reservations still in flight (booked estimates not yet settled)."""
        self._roll(now)
        return sum(est for day, est in self._held.values() if day == self._day)

    def set_cap(self, usd: float) -> None:
        self.policy.daily_cap_usd = max(0.0, float(usd))

    def allows(self, priority: Priority, now: datetime, est_usd: float = 0.0) -> bool:
        """True if a call of ``priority`` costing up to ``est_usd`` fits under its threshold."""
        self._roll(now)
        limit = self.policy.threshold(priority) - 1e-9   # float sums (0.69+0.01+0.2)
        if self._spent >= limit:
            return False
        return self._spent + max(0.0, est_usd) <= limit + 1e-9

    def add(self, usd: float, now: datetime) -> None:
        self._roll(now)
        self._spent += max(0.0, float(usd))

    def reserve(self, priority: Priority, now: datetime, est_usd: float) -> Optional[int]:
        """Atomically check and book ``est_usd`` (a true upper bound). Returns a token
        for ``settle``, or None when the call would cross its priority's threshold."""
        self._roll(now)
        if not self.allows(priority, now, est_usd):
            return None
        self._next += 1
        self._held[self._next] = (self._day, max(0.0, float(est_usd)))
        self._spent += max(0.0, float(est_usd))
        return self._next

    def settle(self, token: Optional[int], actual_usd: float, now: datetime) -> None:
        """Replace a reservation by the real cost. A reservation from an earlier
        ledger day is just released (that day is over); the real cost of a call
        that straddled 04:00 is booked to the day it was reserved in, i.e. dropped."""
        if token is None or token not in self._held:
            return
        day, est = self._held.pop(token)
        self._roll(now)
        if day == self._day:
            self._spent += max(0.0, float(actual_usd)) - est
            self._spent = max(0.0, self._spent)


# ============================================================== backend seam

#: Error kinds where the request reached the provider and may have been billed at
#: a cost we can't read (no usage block came back).
MAYBE_BILLED_KINDS = frozenset({"timeout", "network", "parse"})


class BackendError(Exception):
    """A backend call failed. ``kind`` is one of: rate_limited | http | network |
    timeout | parse | config | blocked. ``sent`` = the request may have reached the
    provider; False for failures before sending (config, blocked, connect errors)."""

    def __init__(self, kind: str, detail: str = "", retry_after: Optional[float] = None,
                 sent: Optional[bool] = None):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail
        self.retry_after = retry_after
        self.sent = sent if sent is not None else kind not in ("config", "blocked")

    @property
    def maybe_billed(self) -> bool:
        """Billed at an unknown cost? (429/4xx/5xx answers are not billed.)"""
        return self.sent and self.kind in MAYBE_BILLED_KINDS


@dataclass
class Note:
    """Call-1 output."""
    text: str
    grounding: list[tuple[str, str]] = field(default_factory=list)  # (uri, title)
    queries: list[str] = field(default_factory=list)
    tokens: dict = field(default_factory=dict)
    searches: int = 0


@dataclass
class Extract:
    """Call-2 output (raw — validated by ``validate_extract``)."""
    data: Any
    tokens: dict = field(default_factory=dict)


class ExplainBackend(Protocol):
    name: str
    model: str
    search_usd: float
    bounds: CallBounds

    async def grounded(self, prompt: str) -> Note: ...

    async def extract(self, prompt: str, schema: dict) -> Extract: ...


PostFn = Callable[[str, dict, dict, float], Awaitable[httpx.Response]]

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_RETRIES = 2
MAX_RETRY_WAIT_S = 20.0                    # explain has a ~20 s budget (§5A)


async def _default_post(url: str, headers: dict, body: dict, timeout: float) -> httpx.Response:
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await client.post(url, headers=headers, json=body)


async def post_json(url: str, headers: dict, body: dict, *, timeout: float,
                    post: Optional[PostFn] = None, sleep=asyncio.sleep,
                    max_retries: int = MAX_RETRIES,
                    guard: Optional[Callable[[], Optional[str]]] = None) -> dict:
    """POST JSON with the ``simmer_llm.openai`` retry pattern (copied, C1).

    429/5xx → exponential back-off + jitter, honouring ``Retry-After`` up to
    ``MAX_RETRY_WAIT_S``; a longer Retry-After gives up at once. Connect errors are
    retried (the request never reached the server); read errors after sending are
    not (it may already be billed). 4xx other than 429 is not retried. ``guard``
    runs before every attempt (e.g. the OpenAI 09:20–09:45 window); a non-empty
    answer stops with ``BackendError("blocked")``. Raises
    ``BackendError``; a final 429 carries ``retry_after`` so the caller can cool off.
    """
    post = post or _default_post
    delay = 1.0
    for attempt in range(max_retries + 1):
        stop = guard() if guard else None      # re-checked before EVERY attempt
        if stop:
            raise BackendError("blocked", stop)
        try:
            resp = await post(url, headers, body, timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            if attempt < max_retries:
                await sleep(min(delay, MAX_RETRY_WAIT_S) + random.uniform(0, 0.5))
                delay *= 2
                continue
            raise BackendError("network", str(e), sent=False) from None
        except httpx.TimeoutException as e:
            raise BackendError("timeout", str(e)) from None
        except Exception as e:  # transport error after sending — no inline retry
            raise BackendError("network", str(e)) from None
        if resp.status_code < 300:
            try:
                return resp.json()
            except Exception as e:
                raise BackendError("parse", f"2xx non-JSON body: {e}") from None
        detail = (resp.text or "")[:200]
        ra_raw = (resp.headers.get("retry-after") or "").strip()
        ra = float(ra_raw) if ra_raw.replace(".", "", 1).isdigit() else None
        if resp.status_code in RETRY_STATUS and attempt < max_retries:
            if ra is not None and ra > MAX_RETRY_WAIT_S:
                raise BackendError("rate_limited" if resp.status_code == 429 else "http",
                                   f"HTTP {resp.status_code}, Retry-After {ra:.0f}s",
                                   retry_after=ra)
            wait = ra if ra is not None else min(delay, MAX_RETRY_WAIT_S)
            log.warning("path_a research HTTP %s (attempt %d/%d), retry in %.1fs",
                        resp.status_code, attempt + 1, max_retries + 1, wait)
            await sleep(wait + random.uniform(0, 0.5))
            delay *= 2
            continue
        kind = "rate_limited" if resp.status_code == 429 else "http"
        raise BackendError(kind, f"HTTP {resp.status_code}: {detail}", retry_after=ra)
    raise BackendError("http", "retries exhausted")  # pragma: no cover


def _parts_text(cand: dict) -> str:
    parts = ((cand.get("content") or {}).get("parts")) or []
    return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()


class GeminiBackend:
    """Gemini ``generateContent`` with ``google_search`` grounding (call 1) and a
    ``responseSchema`` extract (call 2, no tools) — the simmer_llm.gemini pattern."""

    ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    MAX_OUT_GROUNDED = 1024
    MAX_OUT_EXTRACT = 1024
    #: in: prompt + note; think: assumed cap (no gemini-3 knob); searches: assumed cap.
    BOUNDS = CallBounds(in_tokens=16_000, out_tokens=MAX_OUT_GROUNDED + MAX_OUT_EXTRACT,
                        think_tokens=16_000, searches=8)

    def __init__(self, api_key: str, model: str = "gemini-3.8-flash", *,
                 thinking: str = "low", timeout: float = 25.0,
                 post: Optional[PostFn] = None, sleep=asyncio.sleep):
        self.name = "gemini"
        self.bounds = self.BOUNDS
        self.model = model
        self.search_usd = GEMINI_SEARCH_USD
        self._key = api_key
        self.thinking = thinking
        self.timeout = timeout
        self._post = post
        self._sleep = sleep

    @property
    def _url(self) -> str:
        return self.ENDPOINT.format(model=self.model)

    @property
    def _headers(self) -> dict:
        return {"x-goog-api-key": self._key, "Content-Type": "application/json"}

    def _thinking(self, grounded: bool) -> dict:
        tc: dict = {"includeThoughts": False}
        if self.model.startswith("gemini-3"):
            tc["thinkingLevel"] = self.thinking if grounded else "low"
        else:
            tc["thinkingBudget"] = 4096 if grounded else 0
        return tc

    @staticmethod
    def _tokens(j: dict) -> dict:
        u = j.get("usageMetadata") or {}
        return {"in": u.get("promptTokenCount") or 0,
                "out": u.get("candidatesTokenCount") or 0,
                "think": u.get("thoughtsTokenCount") or 0}

    async def grounded(self, prompt: str) -> Note:
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "tools": [{"google_search": {}}],
                "generationConfig": {"maxOutputTokens": self.MAX_OUT_GROUNDED,
                                     "thinkingConfig": self._thinking(True)}}
        j = await post_json(self._url, self._headers, body, timeout=self.timeout,
                            post=self._post, sleep=self._sleep)
        try:
            cand = (j.get("candidates") or [{}])[0]
            gm = cand.get("groundingMetadata") or {}
            chunks = [((c.get("web") or {}).get("uri", ""), (c.get("web") or {}).get("title", ""))
                      for c in (gm.get("groundingChunks") or [])]
            queries = list(gm.get("webSearchQueries") or [])
            return Note(text=_parts_text(cand), grounding=[c for c in chunks if c[0]],
                        queries=queries, tokens=self._tokens(j), searches=len(queries))
        except Exception as e:
            raise BackendError("parse", f"gemini grounded: {e}") from None

    async def extract(self, prompt: str, schema: dict) -> Extract:
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json",
                                     "responseSchema": gemini_schema(schema),
                                     "maxOutputTokens": self.MAX_OUT_EXTRACT,
                                     "thinkingConfig": self._thinking(False)}}
        j = await post_json(self._url, self._headers, body, timeout=self.timeout,
                            post=self._post, sleep=self._sleep)
        try:
            cand = (j.get("candidates") or [{}])[0]
            return Extract(data=_parts_text(cand), tokens=self._tokens(j))
        except Exception as e:
            raise BackendError("parse", f"gemini extract: {e}") from None


class OpenAIBackend:
    """OpenAI Responses API ``web_search`` (call 1) + strict ``json_schema`` (call 2) —
    the simmer_llm.openai pattern. Second opinion only; never 09:20–09:45 ET (C4)."""

    ENDPOINT = "https://api.openai.com/v1/responses"
    MAX_OUT_GROUNDED = 1500          # includes reasoning tokens
    MAX_OUT_EXTRACT = 800
    MAX_TOOL_CALLS = 3
    #: web pages are billed as input (~28K per read, §11) → 60K assumed cap.
    BOUNDS = CallBounds(in_tokens=60_000, out_tokens=MAX_OUT_GROUNDED + MAX_OUT_EXTRACT,
                        think_tokens=0, searches=MAX_TOOL_CALLS)

    def __init__(self, api_key: str, model: str = "gpt-6-luna", *, effort: str = "low",
                 context_size: str = "low", timeout: float = 40.0,
                 post: Optional[PostFn] = None, sleep=asyncio.sleep,
                 clock: Optional[Callable[[], datetime]] = None):
        self.name = "openai"
        self.bounds = self.BOUNDS
        self._clock = clock or _utcnow
        self.model = model
        self.search_usd = OPENAI_SEARCH_USD
        self._key = api_key
        self.effort = effort
        self.context_size = context_size
        self.timeout = timeout
        self._post = post
        self._sleep = sleep

    @property
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"}

    def _guard(self) -> Optional[str]:
        """C4 on the wall clock, before each attempt: the attempt (up to its timeout)
        must end before 09:20 ET or start at/after 09:45 ET."""
        if openai_window_blocked(self._clock(), self.timeout):
            return "openai_blackout_0920_0945"
        return None

    @staticmethod
    def _output(j: dict) -> tuple[str, list[tuple[str, str]], int]:
        chunks, cites, searches = [], [], 0
        for item in (j.get("output") or []):
            if item.get("type") == "web_search_call":
                searches += 1
            if item.get("type") != "message":
                continue
            for c in (item.get("content") or []):
                if c.get("type") == "output_text":
                    chunks.append(c.get("text", ""))
                    for a in (c.get("annotations") or []):
                        if a.get("type") == "url_citation" and a.get("url"):
                            cites.append((a["url"], a.get("title", "")))
        return "".join(chunks).strip(), cites, searches

    @staticmethod
    def _tokens(j: dict) -> dict:
        u = j.get("usage") or {}
        d = u.get("output_tokens_details") or {}
        out = u.get("output_tokens") or 0
        think = d.get("reasoning_tokens") or 0
        # OpenAI's output_tokens already include reasoning — bill them once.
        return {"in": u.get("input_tokens") or 0, "out": max(0, out - think), "think": think}

    async def grounded(self, prompt: str) -> Note:
        body = {"model": self.model, "input": prompt,
                "tools": [{"type": "web_search", "search_context_size": self.context_size}],
                "reasoning": {"effort": self.effort},
                "max_output_tokens": self.MAX_OUT_GROUNDED,
                "max_tool_calls": self.MAX_TOOL_CALLS}
        j = await post_json(self.ENDPOINT, self._headers, body, timeout=self.timeout,
                            post=self._post, sleep=self._sleep, guard=self._guard)
        text, cites, searches = self._output(j)
        return Note(text=text, grounding=cites, tokens=self._tokens(j),
                    searches=max(searches, 1 if cites else 0))

    async def extract(self, prompt: str, schema: dict) -> Extract:
        body = {"model": self.model, "input": prompt, "reasoning": {"effort": "low"},
                "max_output_tokens": self.MAX_OUT_EXTRACT,
                "text": {"format": {"type": "json_schema", "name": "explain",
                                    "strict": True, "schema": openai_schema(schema)}}}
        j = await post_json(self.ENDPOINT, self._headers, body, timeout=self.timeout,
                            post=self._post, sleep=self._sleep, guard=self._guard)
        text, _, _ = self._output(j)
        return Extract(data=text, tokens=self._tokens(j))


class FakeBackend:
    """Deterministic backend for tests and the lab (no network).

    ``responder(prompt) -> (note_text, extract_payload)`` decides the answer; the
    payload goes through the same validator / date check / reconcile as a live one,
    so contract tests exercise the real degrade paths. ``fail`` raises a
    ``BackendError`` of that kind on call 1 (e.g. "rate_limited", "timeout").
    """

    def __init__(self, responder: Optional[Callable[[str], tuple[str, Any]]] = None, *,
                 payload: Any = None, note: str = "fake note",
                 grounding: Sequence[tuple[str, str]] = (), fail: Optional[str] = None,
                 retry_after: Optional[float] = None, tokens: Optional[dict] = None,
                 searches: int = 0, model: str = "fake", delay_s: float = 0.0):
        self.name = "fake"
        self.model = model
        self.search_usd = 0.0
        self._responder = responder
        self._payload = payload
        self._note = note
        self._grounding = list(grounding)
        self._fail = fail
        self._retry_after = retry_after
        self._tokens = tokens or {}
        self._searches = searches
        self._delay = delay_s
        self._last: Any = None
        self.calls = 0
        t = self._tokens
        self.bounds = CallBounds(in_tokens=2 * int(t.get("in") or 0),
                                 out_tokens=2 * int(t.get("out") or 0),
                                 think_tokens=2 * int(t.get("think") or 0),
                                 searches=searches)

    async def grounded(self, prompt: str) -> Note:
        self.calls += 1
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._fail:
            raise BackendError(self._fail, "fake failure", retry_after=self._retry_after)
        if self._responder is not None:
            note, self._last = self._responder(prompt)
        else:
            note, self._last = self._note, self._payload
        return Note(text=note, grounding=self._grounding, tokens=dict(self._tokens),
                    searches=self._searches)

    async def extract(self, prompt: str, schema: dict) -> Extract:
        return Extract(data=self._last, tokens=dict(self._tokens))


# ============================================================== validator (§7.5)

MAX_CAUSE_WORDS = 12
MAX_QUOTE_CHARS = 300

_EVENT_SYNONYMS: list[tuple[EventType, tuple[str, ...]]] = [
    (EventType.NONE, ("none", "no news", "nothing", "n/a", "unknown")),
    (EventType.MNA, ("m&a", "mna", "merger", "acquisition", "acquire", "takeover",
                     "buyout", "deal")),
    (EventType.EARNINGS, ("earnings", "eps", "quarterly results", "results", "beat",
                          "miss")),
    (EventType.GUIDANCE, ("guidance", "outlook", "forecast", "pre-announce")),
    (EventType.ANALYST, ("analyst", "upgrade", "downgrade", "price target", "rating",
                         "initiat")),
    (EventType.REGULATORY, ("regulatory", "fda", "approval", "ruling", "regulator",
                            "sec", "ftc", "doj approv", "clearance")),
    (EventType.CONTRACT, ("contract", "partnership", "partner", "agreement", "award",
                          "order win")),
    (EventType.PRODUCT, ("product", "launch", "recall", "release", "unveil")),
    (EventType.KEY_PERSON, ("key_person", "key person", "tweet", "x post", "x.com",
                            "social post", "remark", "interview")),
    (EventType.EXEC_CHANGE, ("exec_change", "executive", "ceo", "cfo", "resign",
                             "appoint", "steps down")),
    (EventType.LEGAL, ("legal", "lawsuit", "probe", "investigation", "subpoena",
                       "settlement", "litigation")),
    (EventType.OFFERING, ("offering", "dilution", "secondary", "convertible",
                          "share sale", "atm program")),
    (EventType.BUYBACK, ("buyback", "repurchase")),
    (EventType.INDEX, ("index", "s&p 500 add", "inclusion", "rebalanc")),
    (EventType.MACRO, ("macro", "policy", "tariff", "fed", "cpi", "jobs report",
                       "sector", "macro_sector", "rates", "export control")),
]


def map_event_type(v: Any) -> EventType:
    """Free text / enum value → ``EventType`` (exact value first, then synonyms; else OTHER)."""
    if isinstance(v, EventType):
        return v
    s = str(v or "").strip().lower()
    if not s:
        return EventType.OTHER
    for e in EventType:
        if s == e.value:
            return e
    for e, pats in _SYNONYM_PATS:
        if any(p.search(s) for p in pats):
            return e
    return EventType.OTHER


def _syn_pat(w: str) -> re.Pattern:
    """Word-start match; short words (≤ 4 chars) must be whole words (plural ok),
    so 'eps' never matches 'steps' and 'sec' never matches 'sector'."""
    tail = r"s?\b" if len(w) <= 4 else ""
    return re.compile(r"(?<![a-z0-9])" + re.escape(w) + tail)


_SYNONYM_PATS = [(e, [_syn_pat(w) for w in words]) for e, words in _EVENT_SYNONYMS]


def map_direction(v: Any) -> Direction:
    s = str(v or "").strip().lower()
    if s in ("up", "bullish", "positive", "long", "higher", "+", "rise", "buy"):
        return "up"
    if s in ("down", "bearish", "negative", "short", "lower", "-", "fall", "sell"):
        return "down"
    return "none"


def to_unit(v: Any) -> tuple[float, bool]:
    """Clamp/rescale a 0–1 score that may arrive as 0–1, 0–10 or 0–100 (§7.5).

    Returns ``(value in [0, 1], rescaled?)``. Garbage → 0.0. Boundary values follow
    Path B's validator: ≤ 1 is already a fraction, ≤ 10 is out of ten, else of 100.
    """
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0, True
    if f != f:  # NaN
        return 0.0, True
    if f <= 1.0:
        return max(0.0, f), False
    if f <= 10.0:
        return f / 10.0, True
    return min(1.0, f / 100.0), True


def clean_cause(v: Any, *, fallback: str) -> str:
    """Concrete cause, ≤ 12 words, never empty (§7.5)."""
    s = re.sub(r"\s+", " ", str(v or "")).strip().strip("\"'").strip()
    s = re.sub(r"^(cause|catalyst)\s*:\s*", "", s, flags=re.I)
    words = s.split(" ") if s else []
    if not words:
        words = fallback.split()
    return " ".join(words[:MAX_CAUSE_WORDS]).rstrip(",;:")


def _truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("true", "yes", "1", "y")


_NOTHING_PAT = re.compile(r"\b(nothing new|no new (catalyst|news)|no (material|fresh) news)\b", re.I)


@dataclass
class RawSource:
    """A cited source before the §7.3 date check."""
    url: str
    publisher: str
    claimed: Optional[datetime]            # what the LLM said (never trusted alone)
    claimed_precise: bool
    quote: str


@dataclass
class Validated:
    nothing_found: bool
    cause: str
    event_type: EventType
    direction: Direction
    novelty: float
    credibility: float
    sources: list[RawSource]
    flags: list[str]


def _decode(data: Any) -> Optional[dict]:
    if isinstance(data, (bytes, bytearray)):
        data = data.decode("utf-8", "replace")
    if isinstance(data, str):
        s = data.strip()
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
        try:
            data = json.loads(s)
        except Exception:
            return None
    if isinstance(data, list):
        data = next((x for x in data if isinstance(x, dict)), None)
    return data if isinstance(data, dict) else None


def _publisher_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def validate_extract(data: Any) -> Optional[Validated]:
    """Strict-schema extract → ``Validated`` (pure). None = malformed beyond repair."""
    d = _decode(data)
    if d is None:
        return None
    flags: list[str] = []
    cause_raw = d.get("cause") or d.get("why_moved") or d.get("one_liner") or ""
    nothing = _truthy(d.get("nothing_found")) or bool(
        _NOTHING_PAT.search(str(cause_raw)) and not d.get("sources"))
    et = map_event_type(d.get("event_type") or d.get("catalyst_type"))
    direction = map_direction(d.get("direction"))
    novelty, r1 = to_unit(d.get("novelty", 0))
    cred, r2 = to_unit(d.get("credibility", d.get("confidence", 0)))
    if r1 or r2:
        flags.append("score_rescaled")
    sources: list[RawSource] = []
    raw_sources = d.get("sources") or []
    if not isinstance(raw_sources, list):
        raw_sources, flags = [], flags + ["bad_sources_field"]
    for s in raw_sources:
        if isinstance(s, str):
            s = {"url": s}
        if not isinstance(s, dict):
            flags.append("bad_source")
            continue
        url = str(s.get("url") or "").strip()
        if urlparse(url).scheme not in ("http", "https") or not urlparse(url).hostname:
            flags.append("bad_source_url")
            continue
        claimed = parse_dt(str(s.get("published_at") or ""))
        sources.append(RawSource(
            url=url,
            publisher=str(s.get("publisher") or "").strip() or _publisher_of(url),
            claimed=claimed[0] if claimed else None,
            claimed_precise=bool(claimed and claimed[1]),
            quote=str(s.get("quote") or "").strip()[:MAX_QUOTE_CHARS]))
    fallback = "no new catalyst in window" if nothing else "unexplained move, cause unclear"
    return Validated(nothing_found=nothing, cause=clean_cause(cause_raw, fallback=fallback),
                     event_type=et, direction=direction, novelty=novelty,
                     credibility=cred, sources=sources, flags=flags)


# ============================================================== date check (§7.3)

FETCH_TIMEOUT_S = 3.0
MAX_PAGE_BYTES = 600_000
FUTURE_SKEW = timedelta(minutes=10)
DEAD_STATUS = {404, 410}
FETCH_UA = "Mozilla/5.0 (compatible; PathA-DateCheck/1.0)"
_X_EPOCH_MS = 1288834974657


def parse_dt(s: str) -> Optional[tuple[datetime, bool]]:
    """Parse a published time → ``(aware datetime, precise?)``.

    ISO 8601 (with ``Z`` / offsets), RFC 2822, and date-only. Date-only and naive
    times are *imprecise*: date-only → 00:00 ET of that day; naive → read as ET.
    'unknown' / '' / garbage → None.
    """
    s = (s or "").strip()
    if not s or s.lower() in ("unknown", "n/a", "none", "null"):
        return None
    iso = s.replace("Z", "+00:00").replace("z", "+00:00")
    iso = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", iso)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
        try:
            return datetime.fromisoformat(iso).replace(tzinfo=ET), False
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        try:
            dt = parsedate_to_datetime(s)
        except Exception:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ET), False
    return dt, True


def x_post_time(url: str) -> Optional[datetime]:
    """Publish time of an X/Twitter post from its snowflake id (§7.3 step 2)."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in ("x.com", "twitter.com")):
        return None
    m = re.search(r"/status(?:es)?/(\d{15,20})", p.path)
    if not m:
        return None
    ms = (int(m.group(1)) >> 22) + _X_EPOCH_MS
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


_META_KEYS_PRIMARY = ("article:published_time", "og:article:published_time")
_META_KEYS_SECONDARY = ("datepublished", "pubdate", "publishdate", "publish-date",
                        "parsely-pub-date", "sailthru.date", "dc.date.issued",
                        "date", "dcterms.created", "article.published")


class _DateParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.ld: list[str] = []
        self.times: list[str] = []
        self._in_ld = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"]
        elif tag == "script" and "ld+json" in a.get("type", "").lower():
            self._in_ld, self._buf = True, []
        elif tag == "time" and a.get("datetime"):
            self.times.append(a["datetime"])

    def handle_data(self, data: str) -> None:
        if self._in_ld:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_ld:
            self.ld.append("".join(self._buf))
            self._in_ld = False


def _ld_dates(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "datePublished" and isinstance(v, str):
                out.append(v)
            elif isinstance(v, (dict, list)):
                out.extend(_ld_dates(v))
    elif isinstance(obj, list):
        for x in obj:
            out.extend(_ld_dates(x))
    return out


def published_time_from_html(html: str) -> Optional[tuple[datetime, bool]]:
    """Read a page's publish time: ``article:published_time`` → JSON-LD
    ``datePublished`` → other date metas → first ``<time datetime>`` (§7.3 step 2)."""
    p = _DateParser()
    try:
        p.feed(html)
        p.close()
    except Exception:
        pass
    cands: list[str] = [p.meta[k] for k in _META_KEYS_PRIMARY if k in p.meta]
    for blob in p.ld:
        try:
            cands.extend(_ld_dates(json.loads(blob)))
        except Exception:
            continue
    cands += [p.meta[k] for k in _META_KEYS_SECONDARY if k in p.meta]
    cands += p.times[:1]
    for c in cands:
        got = parse_dt(c)
        if got:
            return got
    return None


class UnsafeURL(Exception):
    """A cited URL the date check refuses to fetch (SSRF guard, review 2026-12-20)."""


ALLOWED_PORTS = {80, 443}
_DEFAULT_PORT = {"http": 80, "https": 443}
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost", ".localdomain", ".lan",
                     ".home", ".corp", ".intranet", ".arpa")
_NUMERICISH = re.compile(r"^(0x[0-9a-f]*|[0-9]+)(\.(0x[0-9a-f]*|[0-9]+))*$")

Resolver = Callable[[str, int], Awaitable[list[str]]]

_NAT64_WKP = ipaddress.ip_network("64:ff9b::/96")         # RFC 6052 well-known prefix
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")     # RFC 8215 local-use
_V4_COMPAT = ipaddress.ip_network("::/96")                # deprecated IPv4-compatible


def embedded_ipv4(ip: ipaddress.IPv6Address) -> Optional[ipaddress.IPv4Address]:
    """The IPv4 address an IPv6 address carries, if any: IPv4-mapped (::ffff:a.b.c.d),
    6to4 (2002::/16), Teredo client, NAT64 64:ff9b::/96 and IPv4-compatible (::/96)."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]
    if ip in _NAT64_WKP or ip in _V4_COMPAT:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_public_ip(ip: "ipaddress.IPv4Address | ipaddress.IPv6Address") -> bool:
    """``is_global`` and not multicast — and for IPv6 that wraps an IPv4 address, the
    IPv4 address must be public too (Python calls 64:ff9b::7f00:1 global). The
    RFC 8215 local-use NAT64 prefix is refused outright (its IPv4 position varies)."""
    if not ip.is_global or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64_LOCAL:
            return False
        v4 = embedded_ipv4(ip)
        if v4 is not None:
            return is_public_ip(v4)
    return True


async def _system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({i[4][0] for i in infos})


def check_url_shape(url: str) -> tuple[str, str, int]:
    """Static part of the SSRF guard → ``(scheme, host, port)``, else ``UnsafeURL``.

    * http/https only, port 80 or 443 only, no credentials in the URL;
    * a literal IP must be canonical and ``is_global``;
    * otherwise a public-looking DNS name: at least one dot (no single-label Docker
      service names like ``edgelane-backend``), no internal suffixes, and not a
      numeric/hex shorthand (``2130706433``, ``0x7f000001``, ``127.1``, ``0``).
    DNS answers are checked separately (``resolve_public``)."""
    try:
        u = httpx.URL(url)
    except Exception as e:
        raise UnsafeURL(f"unparseable URL: {e}") from None
    scheme = u.scheme.lower()
    if scheme not in _DEFAULT_PORT:
        raise UnsafeURL(f"scheme {scheme!r}")
    if u.userinfo:
        raise UnsafeURL("credentials in URL")
    host = (u.host or "").lower().rstrip(".")
    port = u.port or _DEFAULT_PORT[scheme]
    if port not in ALLOWED_PORTS:
        raise UnsafeURL(f"port {port}")
    if not host:
        raise UnsafeURL("no host")
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is not None:
        if not is_public_ip(ip):
            raise UnsafeURL(f"non-global IP {ip}")
        return scheme, host, port
    if _NUMERICISH.match(host):
        raise UnsafeURL(f"numeric host shorthand {host!r}")
    if "." not in host or host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        raise UnsafeURL(f"not a public DNS name: {host!r}")
    return scheme, host, port


async def resolve_public(host: str, port: int, resolver: Optional[Resolver] = None) -> str:
    """Resolve ``host`` and require EVERY address to be ``is_global`` (a public name
    pointing at loopback — ``localtest.me``, ``127.0.0.1.nip.io`` — is refused).
    Returns the IP to pin the connection to, so DNS rebinding can't switch it."""
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is not None:
        if not is_public_ip(ip):
            raise UnsafeURL(f"non-global IP {ip}")
        return str(ip)
    try:
        addrs = await (resolver or _system_resolver)(host, port)
    except UnsafeURL:
        raise
    except Exception as e:
        raise UnsafeURL(f"{host} did not resolve: {e}") from None
    if not addrs:
        raise UnsafeURL(f"{host} did not resolve")
    for a in addrs:
        try:
            ok = is_public_ip(ipaddress.ip_address(str(a).split("%")[0]))
        except ValueError:
            ok = False
        if not ok:
            raise UnsafeURL(f"{host} resolves to non-global {a}")
    return str(addrs[0])


def pinned_request(url: str, scheme: str, host: str, port: int, ip: str,
                   ua: str = FETCH_UA) -> httpx.Request:
    """GET to the pinned IP, keeping the original Host header and the TLS SNI /
    certificate name (``sni_hostname``), so TLS still verifies the real host."""
    target = httpx.URL(url).copy_with(host=ip)
    host_hdr = host if port == _DEFAULT_PORT[scheme] else f"{host}:{port}"
    ext = {"sni_hostname": host} if scheme == "https" else {}
    return httpx.Request("GET", target, headers={
        "Host": host_hdr, "User-Agent": ua, "Accept": "text/html"}, extensions=ext)


@dataclass
class PageTime:
    dt: Optional[datetime]
    precise: bool
    final_url: str
    status: int = 200                     # 404/410 = dead link (likely fabricated URL)


MAX_REDIRECTS = 5
_REDIRECT_STATUS = {301, 302, 303, 307, 308}


async def fetch_published_time(url: str, *, timeout: float = FETCH_TIMEOUT_S,
                               max_bytes: int = MAX_PAGE_BYTES,
                               resolver: Optional[Resolver] = None,
                               transport: Optional[httpx.AsyncBaseTransport] = None
                               ) -> Optional[PageTime]:
    """Fetch ``url`` politely and read its publish time (§7.3 step 2). None on failure.

    SSRF guard on **every hop** (redirects are followed by hand, ≤ 5):
    ``check_url_shape`` → ``resolve_public`` → connect to the pinned IP with the
    original Host header and SNI. GET only, ``timeout`` total, ``max_bytes`` cap.
    ``resolver`` / ``transport`` are test seams; the guard runs regardless.
    """
    async def _go(c: httpx.AsyncClient) -> Optional[PageTime]:
        cur = url
        for _ in range(MAX_REDIRECTS + 1):
            scheme, host, port = check_url_shape(cur)
            ip = await resolve_public(host, port, resolver)
            r = await c.send(pinned_request(cur, scheme, host, port, ip), stream=True)
            try:
                if r.status_code in _REDIRECT_STATUS and r.headers.get("location"):
                    cur = str(httpx.URL(cur).join(r.headers["location"]))
                    continue
                if r.status_code in DEAD_STATUS:
                    return PageTime(None, False, cur, r.status_code)
                if r.status_code >= 400:       # 403 bot wall etc. → time unknown
                    return None
                ctype = r.headers.get("content-type", "").lower()
                if ctype and "html" not in ctype and "xml" not in ctype:
                    return PageTime(None, False, cur)
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) >= max_bytes:
                        break
                got = published_time_from_html(buf[:max_bytes].decode("utf-8", "replace"))
                return PageTime(got[0] if got else None, bool(got and got[1]), cur)
            finally:
                await r.aclose()
        return None                            # too many redirects

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                     transport=transport) as c:
            return await asyncio.wait_for(_go(c), timeout)
    except UnsafeURL as e:
        log.info("date check refused %s: %s", url[:120], e)
        return None
    except Exception as e:
        log.debug("date check fetch failed for %s: %s", url[:120], e)
        return None


FetchFn = Callable[[str], Awaitable[Optional[PageTime]]]


# ------------------------------------------------- a page's TEXT (spec §18.32) ---
# The reader above returns a publish time only. The owner's note may carry a URL whose
# words are needed; this reads them behind the SAME guard, with no way round it.
NOTE_UA = "Mozilla/5.0 (compatible; PathA-NoteCheck/1.0)"     # never a browser's
NOTE_TIMEOUT_S = 10.0                  # in all, redirects included
NOTE_MAX_BYTES = 200_000
NOTE_MAX_REDIRECTS = 3
NOTE_TEXT_CHARS = 4000

#: elements whose whole content is dropped (never shown text)
_DROP_ELEMENTS = ("script", "style", "noscript", "template", "svg", "head")


@dataclass
class PageText:
    text: str                             # "" when the page could not be read
    final_url: str
    error: Optional[str] = None           # why not, in plain words (never the page's)


#: A–Z → a–z and nothing else: ``str.lower()`` can change a string's length ("İ"
#: becomes two characters), and the scan below indexes both strings alike.
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def html_to_text(html: str, limit: int = NOTE_TEXT_CHARS) -> str:
    """Plain text of an HTML page: scripts and styles dropped, tags removed, entities
    decoded, white space collapsed, cut to ``limit`` characters.

    One pass with ``str.find`` — the time is linear in the page's size whatever is in
    it. (Two regexes did this before; on a page of unclosed ``<script `` or bare ``<``
    they took tens of seconds, on the event loop, where no timeout can stop them —
    review, 2026-12-29.) A tag or dropped element that is never closed ends the text:
    what follows it is not shown text. ``<head>`` also ends at ``<body`` — HTML lets a
    page leave ``</head>`` out."""
    from html import unescape
    s = html or ""
    low = s.translate(_ASCII_LOWER)                           # same length as ``s``
    n, i = len(s), 0
    out: list[str] = []
    memo: dict[str, tuple[int, int]] = {}                    # needle → (searched from, found)

    def named(at: int, name: str) -> bool:
        """Is ``name`` at ``at`` a whole tag name (``head``, not ``header``)?"""
        return low.startswith(name, at) and not low[at + len(name):at + len(name) + 1].isalnum()

    def find_tag(open_: str, name: str, start: int) -> int:
        """First ``<name`` / ``</name`` (a whole name) at or after ``start``; -1 if none.
        Remembered per needle, so repeated searches stay linear in all."""
        needle = open_ + name
        frm, got = memo.get(needle, (-1, -2))
        if got != -2 and frm <= start and (got == -1 or got >= start):
            return got
        at = low.find(needle, start)
        while at >= 0 and not named(at + len(open_), name):
            at = low.find(needle, at + 1)
        memo[needle] = (start, at)
        return at

    while i < n:
        lt = s.find("<", i)
        if lt < 0:
            out.append(s[i:])
            break
        if lt > i:
            out.append(s[i:lt])
        out.append(" ")
        if low.startswith("!--", lt + 1):                    # a comment
            end = s.find("-->", lt + 4)
            if end < 0:
                break
            i = end + 3
            continue
        name = next((t for t in _DROP_ELEMENTS if named(lt + 1, t)), None)
        if name is not None:                                  # skip to after its end tag
            close = find_tag("</", name, lt + 1 + len(name))
            if name == "head":
                body = find_tag("<", "body", lt + 5)
                if body >= 0 and (close < 0 or body < close):
                    i = body                                  # no </head>: the body starts
                    continue
            if close < 0:
                break
            gt = s.find(">", close)
        else:
            gt = s.find(">", lt + 1)
        if gt < 0:                                            # never closed: no text after it
            break
        i = gt + 1
    return " ".join(unescape("".join(out)).split())[:max(0, int(limit))]


async def fetch_text(url: str, *, timeout: float = NOTE_TIMEOUT_S,
                     max_bytes: int = NOTE_MAX_BYTES,
                     resolver: Optional[Resolver] = None,
                     transport: Optional[httpx.AsyncBaseTransport] = None) -> PageText:
    """Read ``url`` and return its text (≤ ``NOTE_TEXT_CHARS``), or why it could not be
    read. Never raises.

    The same SSRF guard as ``fetch_published_time``, on **every hop** (redirects are
    followed by hand, ≤ ``NOTE_MAX_REDIRECTS``): ``check_url_shape`` →
    ``resolve_public`` → the pinned IP with the original Host and SNI. GET only,
    http(s) only, ``timeout`` in all, at most ``max_bytes`` read. ``resolver`` /
    ``transport`` are test seams; the guard runs regardless. The text is untrusted
    data: the caller fences it."""
    async def _go(c: httpx.AsyncClient) -> PageText:
        cur = url
        for _ in range(NOTE_MAX_REDIRECTS + 1):
            scheme, host, port = check_url_shape(cur)
            ip = await resolve_public(host, port, resolver)
            r = await c.send(pinned_request(cur, scheme, host, port, ip, NOTE_UA), stream=True)
            try:
                if r.status_code in _REDIRECT_STATUS and r.headers.get("location"):
                    cur = str(httpx.URL(cur).join(r.headers["location"]))
                    continue
                if r.status_code >= 400:
                    return PageText("", cur, f"the site answered {r.status_code}")
                ctype = r.headers.get("content-type", "").lower()
                if ctype and "html" not in ctype and "text/plain" not in ctype:
                    return PageText("", cur, "not a web page")
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) >= max_bytes:
                        break
                text = html_to_text(buf[:max_bytes].decode("utf-8", "replace"))
                if not text:
                    return PageText("", cur, "the page has no readable text")
                return PageText(text, cur)
            finally:
                await r.aclose()
        return PageText("", cur, "too many redirects")

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                     transport=transport) as c:
            return await asyncio.wait_for(_go(c), timeout)
    except UnsafeURL as e:
        log.info("note link refused %s: %s", str(url)[:120], e)
        return PageText("", str(url), "not a public web address")
    except asyncio.TimeoutError:
        return PageText("", str(url), "timed out")
    except Exception as e:                                        # noqa: BLE001
        return PageText("", str(url), f"could not be fetched ({type(e).__name__})")


async def verify_sources(raw: Sequence[RawSource], window_start: datetime,
                         now: datetime, fetch: Optional[FetchFn],
                         *, max_parallel: int = 4) -> tuple[list[Source], int, list[str]]:
    """§7.3 steps 2–3. Returns ``(kept, dropped_count, flags)``.

    * code-read precise time inside [window_start, now + 10 min] → **verified**;
    * code-read precise time before the window → **dropped**;
    * a time in the future (> 10 min after ``now``, code-read or claimed) → dropped,
      flagged ``future_publish_time`` (outside the window; in a backdated replay it
      is look-ahead — grounded search can't time-travel, §7.4);
    * a bare homepage URL → removed, flagged ``not_an_article``;
    * code-read *imprecise* time (date-only / no zone) on a day before the window's
      ET day → dropped; otherwise unverified;
    * no code-read time: the LLM's own claimed time before the window → dropped
      (its own words say stale); otherwise kept **unverified** (C6: shown, can never
      raise conviction);
    * the page answers 404/410 → removed as a **dead link** (flag ``dead_link``; the
      live smoke of 2026-12-20 found the model inventing plausible URL slugs). Not
      counted in ``dropped`` (that is the stale count).
    Duplicate URLs count once.
    """
    flags: list[str] = []
    seen: set[str] = set()
    uniq: list[RawSource] = []
    for r in raw:
        if r.url in seen:
            continue
        seen.add(r.url)
        uniq.append(r)
    sem = asyncio.Semaphore(max_parallel)

    async def page_time(r: RawSource) -> Optional[PageTime]:
        xt = x_post_time(r.url)
        if xt is not None:
            return PageTime(xt, True, r.url)
        if fetch is None:
            return None
        async with sem:
            try:
                return await fetch(r.url)
            except Exception:
                return None

    pages = await asyncio.gather(*(page_time(r) for r in uniq))
    ws_day = to_et(window_start).date()
    kept: list[Source] = []
    dropped = 0
    for r, pt in zip(uniq, pages):
        if urlparse(r.url).path.strip("/") == "" and x_post_time(r.url) is None:
            flags.append("not_an_article")     # a bare homepage is not a source
            continue
        if pt is not None and pt.status in DEAD_STATUS:
            flags.append("dead_link")
            continue
        publisher = r.publisher
        if pt is not None and pt.final_url and (not publisher or "vertexaisearch" in publisher):
            publisher = _publisher_of(pt.final_url)
        url = pt.final_url if (pt and pt.final_url and "grounding-api-redirect" in r.url) else r.url
        t = pt.dt if pt else None
        if t is not None and pt is not None and pt.precise:
            if t < window_start:
                dropped += 1
                continue
            if t > now + FUTURE_SKEW:
                flags.append("future_publish_time")
                dropped += 1
                continue
            if r.claimed and abs((r.claimed - t).total_seconds()) > 86400:
                flags.append("claimed_time_mismatch")
            kept.append(Source(url, publisher, t, r.quote, verified=True,
                               origin="x_post" if x_post_time(r.url) else "page"))
            continue
        if t is not None:  # imprecise code time
            if to_et(t).date() < ws_day:
                dropped += 1
                continue
            kept.append(Source(url, publisher, r.claimed or t, r.quote, verified=False))
            continue
        if r.claimed is not None and (
                (r.claimed_precise and r.claimed < window_start)
                or (not r.claimed_precise and to_et(r.claimed).date() < ws_day)):
            dropped += 1
            continue
        if r.claimed is not None and r.claimed_precise and r.claimed > now + FUTURE_SKEW:
            flags.append("future_publish_time")
            dropped += 1
            continue
        kept.append(Source(url, publisher, r.claimed, r.quote, verified=False))
    if dropped:
        flags.append(f"dropped_stale:{dropped}")
    return kept, dropped, flags


# ------------------------------------------------------------ feed cross-check

#: Origins whose ``published_at`` was set by code (provider feed, webhook, golden).
CODE_DATED_ORIGINS = ("feed", "webhook", "golden")
_STOP = frozenset("the a an and or of to in on for with by at from as is are was were be "
                  "its it this that after over into amid says said report reports new".split())
FEED_MATCH_MIN_OVERLAP = 0.5
FEED_MATCH_MIN_WORDS = 3


def _norm_url(u: str) -> str:
    p = urlparse(u.strip())
    host = (p.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    return host + p.path.rstrip("/")


def _words(text: str) -> frozenset[str]:
    return frozenset(w for w in re.findall(r"[a-z0-9$%.]+", (text or "").lower())
                     if len(w) >= 3 and w not in _STOP)


def headline_overlap(a: str, b: str) -> tuple[float, int]:
    """Overlap coefficient of content words, and the shared-word count."""
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return 0.0, 0
    k = len(wa & wb)
    return k / min(len(wa), len(wb)), k


FEED_TAG_MIN_RELEVANCE = 0.9     # feeds set relevance 1.0 when the symbol is tagged/named


def names_ticker(item: NewsItem, ticker: str, aliases: Sequence[str] = ()) -> bool:
    """Does a feed item name the ticker? (lead, 2026-12-20) — the provider tagged it
    (``item.ticker`` matches with relevance ≥ 0.9), or the ticker as a whole word, or
    a company alias, appears in the headline. 'AMD' inside 'AMDOCS' doesn't count."""
    t = (ticker or "").upper()
    if (item.ticker or "").upper() == t and item.relevance >= FEED_TAG_MIN_RELEVANCE:
        return True
    head = item.headline or ""
    if t and re.search(rf"(?<![A-Za-z0-9]){re.escape(t)}(?![A-Za-z0-9])", head):
        return True
    return any(a and re.search(rf"(?<![A-Za-z0-9]){re.escape(a)}(?![A-Za-z0-9])", head, re.I)
               for a in aliases)


def cross_check_feed(kept: list[Source], cause: str, feed: Sequence[NewsItem],
                     window_start: datetime, now: datetime, *, ticker: str = "",
                     direction: Direction = "none", aliases: Sequence[str] = ()
                     ) -> tuple[list[Source], int, list[str]]:
    """Verify sources against code-dated feed items (§7.3, C6) — used after the page
    fetch, for whatever is still unverified (the 2026-12-20 smoke: major news sites
    answer 403).

    1. A kept, unverified source whose URL is a feed item's URL takes the feed's
       time: in window → verified (``origin="feed"``); before it → dropped (stale).
    2. If nothing is verified yet, one feed item may be **added** as a verified
       source (``origin="feed_match"``, flag ``feed_match``) only if ALL hold:
       (a) it names the ticker (``names_ticker``); (b) its direction equals the
       explanation's direction, and that direction is up/down; (c) its provider time
       is inside [window_start, now]; (d) its headline matches the cause or a quote
       (≥ 50 % content-word overlap, ≥ 3 shared words). A word match alone never
       lifts conviction past the C6 cap (review, 2026-12-20).
    Returns ``(kept, newly_dropped, flags)``.
    """
    flags: list[str] = []
    dated = [i for i in feed if i.published_at is not None and i.origin in CODE_DATED_ORIGINS]
    if not dated:
        return kept, 0, flags
    by_url: dict[str, datetime] = {}
    for it in dated:
        for src in it.sources:
            if src.url:
                by_url.setdefault(_norm_url(src.url), it.published_at)
    out: list[Source] = []
    dropped = 0
    for src in kept:
        t = by_url.get(_norm_url(src.url)) if not src.verified else None
        if t is None:
            out.append(src)
        elif t < window_start:
            dropped += 1
        elif t <= now + FUTURE_SKEW:
            out.append(Source(src.url, src.publisher, t, src.quote, verified=True,
                              origin="feed"))
            flags.append("verified_via_feed")
        else:
            out.append(src)
    if not any(x.verified for x in out) and direction in ("up", "down"):
        texts = [cause] + [x.quote for x in out if x.quote]
        best: Optional[tuple[float, NewsItem]] = None
        for it in dated:
            if not (window_start <= it.published_at <= now):
                continue
            if it.direction != direction or not names_ticker(it, ticker, aliases):
                continue
            for t in texts:
                ov, k = headline_overlap(t, it.headline)
                if ov >= FEED_MATCH_MIN_OVERLAP and k >= FEED_MATCH_MIN_WORDS:
                    if best is None or ov > best[0]:
                        best = (ov, it)
        if best is not None:
            it = best[1]
            src0 = it.sources[0] if it.sources else None
            out.append(Source(src0.url if src0 else "", src0.publisher if src0 else "feed",
                              it.published_at, it.headline, verified=True,
                              origin="feed_match"))
            flags.append("feed_match")
    return out, dropped, flags


def _reconcile(v: Validated, kept: list[Source], dropped: int,
               flags: list[str]) -> tuple[bool, EventType, Direction, str, float, float]:
    """Contradiction / degrade rules (spec §14 contract tests). Returns
    ``(nothing_found, event_type, direction, cause, novelty, credibility)``.

    1. said nothing, cites nothing → clean "nothing new".
    2. said nothing, but kept sources → contradiction: credibility ≤ 0.3; found only
       if a kept source is verified in-window, else stays nothing-new.
    3. said found, every cited source dropped as stale → nothing new (old story).
    4. said found, cited no sources at all → kept, credibility ≤ 0.2 (C6 caps it anyway).
    5. said found with event_type 'none' → event_type OTHER.
    """
    nothing, et, d = v.nothing_found, v.event_type, v.direction
    cause, nov, cred = v.cause, v.novelty, v.credibility
    any_verified = any(s.verified for s in kept)
    if nothing and kept:
        flags.append("contradiction:nothing_found_with_sources")
        cred = min(cred, 0.3)
        nothing = not any_verified
    elif not nothing and not kept and dropped:
        flags.append("all_sources_stale")
        nothing = True
    elif not nothing and not kept:
        flags.append("no_sources_cited")
        cred = min(cred, 0.2)
    if nothing:
        et, d, nov = EventType.NONE, "none", 0.0
        if "all_sources_stale" in flags:
            cause = clean_cause("stale: " + cause, fallback="no new catalyst in window")
    elif et is EventType.NONE:
        flags.append("contradiction:found_with_type_none")
        et = EventType.OTHER
    return nothing, et, d, cause, nov, cred


# ============================================================== researcher

#: OpenAI blackout (C4): Path B's one catalyst read of the day runs at 09:25 ET.
OPENAI_BLACKOUT_ET = ((9, 20), (9, 45))


def in_openai_blackout(now: datetime) -> bool:
    t = to_et(now)
    (h0, m0), (h1, m1) = OPENAI_BLACKOUT_ET
    return (h0, m0) <= (t.hour, t.minute) < (h1, m1)


def openai_window_blocked(start: datetime, duration_s: float) -> bool:
    """Would a call running from ``start`` for up to ``duration_s`` touch 09:20–09:45 ET?"""
    a = to_et(start)
    b = a + timedelta(seconds=max(0.0, duration_s))
    for day in {a.date(), b.date()}:
        (h0, m0), (h1, m1) = OPENAI_BLACKOUT_ET
        lo = datetime(day.year, day.month, day.day, h0, m0, tzinfo=ET)
        hi = datetime(day.year, day.month, day.day, h1, m1, tzinfo=ET)
        if a < hi and b >= lo:
            return True
    return False


WALL_CLOCK_TOLERANCE_S = 60.0


CALL_LOG_MAX = 1000   # Researcher.calls keeps the newest N entries


class Researcher:
    """Owns Path A's research budget: cost ledger, concurrency limit, back-off (C4).

    One per process (``default_researcher()``); tests build their own. Backends are
    passed in by name → instance; ``make_backend`` builds live ones from settings.
    """

    def __init__(self, backends: Optional[dict[str, ExplainBackend]] = None, *,
                 ledger: Optional[CostLedger] = None, max_concurrent: int = 3,
                 fetch: Optional[FetchFn] = fetch_published_time,
                 clock: Callable[[], datetime] = _utcnow,
                 default_cooldown_s: float = 30.0):
        self.backends: dict[str, ExplainBackend] = dict(backends or {})
        self.ledger = ledger or CostLedger()
        self.max_concurrent = max_concurrent
        self.fetch = fetch
        self.clock = clock
        self.default_cooldown_s = default_cooldown_s
        self._sem: Optional[asyncio.Semaphore] = None
        self._cooldown_until: dict[str, float] = {}
        # per-call log (→ pa_llm_calls); bounded so a long-running loop can't grow it forever
        self.calls: deque[dict] = deque(maxlen=CALL_LOG_MAX)

    def _semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.max_concurrent)
        return self._sem

    def cooling(self, name: str) -> bool:
        return time.monotonic() < self._cooldown_until.get(name, 0.0)

    def _cool(self, name: str, retry_after: Optional[float]) -> None:
        wait = retry_after if retry_after else self.default_cooldown_s
        self._cooldown_until[name] = time.monotonic() + wait

    def get_backend(self, name: str) -> ExplainBackend:
        if name not in self.backends:
            self.backends[name] = make_backend(name)
        return self.backends[name]

    async def explain(self, ticker: str, move_desc: str, window_start: datetime,
                      backend: str = "gemini", *, now: Optional[datetime] = None,
                      prompt_version: str = DEFAULT_EXPLAIN,
                      priority: Priority = "breaking",
                      feed: Optional[Sequence[NewsItem]] = None,
                      aliases: Sequence[str] = ()) -> Explanation:
        """The fast 'why did it move' call (§5A step 2). Never raises.

        ``feed``: code-dated headlines for this ticker (simmer_news / webhook), used
        to verify sources the page fetch couldn't date (``cross_check_feed``);
        ``aliases``: company names that count as naming the ticker.
        Live backends require ``now`` within 60 s of the wall clock: the ledger day
        and the OpenAI window are wall-clock rules (review, 2026-12-20).
        """
        now = now or self.clock()
        t0 = time.monotonic()
        try:
            spec = get_prompt(prompt_version)
        except KeyError:
            return _degraded(ticker, now, prompt_version, backend, "unknown_prompt_version",
                             0.0, 0.0, [])
        if spec.grounded is None:
            return _degraded(ticker, now, prompt_version, backend, "not_an_explain_prompt",
                             0.0, 0.0, [])

        def fail(err: str, cost: float = 0.0, flags: Optional[list[str]] = None) -> Explanation:
            return _degraded(ticker, now, spec.version, backend, err,
                             time.monotonic() - t0, cost, flags or [])

        if backend != "fake" and abs((now - self.clock()).total_seconds()) > WALL_CLOCK_TOLERANCE_S:
            return fail("now_not_wall_clock")
        if self.cooling(backend):
            return fail("rate_limited_backoff")
        try:
            be = self.get_backend(backend)
        except BackendError as e:
            return fail(e.kind + (f": {e.detail}" if e.detail else ""))
        if backend == "openai" and openai_window_blocked(
                now, 2 * float(getattr(be, "timeout", 40.0))):
            return fail("openai_blackout_0920_0945")
        est = upper_bound_usd(be.model, be.bounds, be.search_usd)
        token = self.ledger.reserve(priority, now, est)   # sync check-and-book
        if token is None:
            return fail("cost_cap")

        ctx = ExplainCtx(ticker=ticker, move_desc=move_desc, window_start=window_start, now=now)
        cost = 0.0
        # Once a request may have been sent, the real cost is unknowable until the
        # call ends cleanly (a crash, or a cancellation from the caller's
        # asyncio.wait_for, may have been billed) → book the reservation. Cancelled
        # while still queued on the semaphore = nothing sent → release it.
        booked: Optional[float] = None
        used = {"in": 0, "out": 0, "think": 0}
        searches = 0
        try:
            async with self._semaphore():
                booked = est                     # from here a request may be sent
                try:
                    note = await be.grounded(spec.grounded(ctx))
                    cost += call_cost_usd(be.model, note.tokens, searches=note.searches,
                                          search_usd=be.search_usd)
                    searches += note.searches
                    for k in used:
                        used[k] += int(note.tokens.get(k) or 0)
                    ext = await be.extract(spec.extract(note.text, ctx), spec.schema)
                    cost += call_cost_usd(be.model, ext.tokens)
                    for k in used:
                        used[k] += int(ext.tokens.get(k) or 0)
                    booked = None
                except BackendError as e:
                    if e.kind == "rate_limited":
                        self._cool(backend, e.retry_after)
                    flags = []
                    if e.maybe_billed:
                        booked = max(cost, est)
                        flags = ["cost_booked_at_estimate"]
                    else:
                        booked = None            # not billed: keep the known part only
                    self._log(ticker, spec.version, be, booked if booked is not None else cost,
                              time.monotonic() - t0, e.kind)
                    return fail(e.kind, booked if booked is not None else cost, flags)
                except asyncio.CancelledError:
                    # CancelledError is a BaseException: the branches above don't see
                    # it. Book the estimate, log it, and let the cancellation through.
                    booked = max(cost, est)
                    self._log(ticker, spec.version, be, booked, time.monotonic() - t0,
                              "cancelled", ["cost_booked_at_estimate"])
                    raise
                except Exception as e:  # defensive: a backend bug must not crash the loop
                    booked = max(cost, est)              # crashed mid-call: may be billed
                    return fail(f"backend_crash: {type(e).__name__}", booked,
                                ["cost_booked_at_estimate"])
        finally:
            self.ledger.settle(token, max(cost, booked) if booked is not None else cost, now)
        overrun = exceeds(be.bounds, used, searches)
        if overrun:
            log.warning("path_a explain cost overrun on %s: used %s, %d searches, bounds %s",
                        be.name, used, searches, be.bounds)

        v = validate_extract(ext.data)
        if v is None:
            self._log(ticker, spec.version, be, cost, time.monotonic() - t0, "malformed")
            return fail("malformed_extract", cost)
        raw = list(v.sources)
        if not raw and note.grounding and not v.nothing_found:
            # The extract dropped the citations; fall back to the grounding chunks.
            raw = [RawSource(u, t or _publisher_of(u), None, False, "") for u, t in note.grounding[:4]]
            v.flags.append("sources_from_grounding")
        kept, dropped, vflags = await verify_sources(raw, window_start, now, self.fetch)
        if feed:
            kept, d2, fflags = cross_check_feed(kept, v.cause, feed, window_start, now,
                                                ticker=ticker, direction=v.direction,
                                                aliases=aliases)
            dropped += d2
            vflags += fflags
        flags = v.flags + vflags + (["cost_overrun"] if overrun else [])
        nothing, et, d, cause, nov, cred = _reconcile(v, kept, dropped, flags)
        latency = time.monotonic() - t0
        self._log(ticker, spec.version, be, cost, latency, None)
        return Explanation(
            ticker=ticker, asked_at=now, event_type=et, cause=cause, direction=d,
            novelty=nov, credibility=cred, sources=kept, prompt_version=spec.version,
            backend=be.name, latency_s=round(latency, 3), cost_usd=round(cost, 6),
            nothing_found=nothing, error=None, dropped_sources=dropped, flags=flags)

    def _log(self, ticker: str, version: str, be: ExplainBackend, cost: float,
             latency: float, error: Optional[str],
             flags: Sequence[str] = ()) -> None:
        self.calls.append({"ticker": ticker, "prompt_version": version, "backend": be.name,
                           "model": be.model, "cost_usd": round(cost, 6),
                           "latency_s": round(latency, 3), "error": error,
                           "flags": list(flags)})


def _degraded(ticker: str, now: datetime, version: str, backend: str, err: str,
              latency: float, cost: float, flags: list[str]) -> Explanation:
    """'Research unavailable' — distinct from 'nothing new'; never raises conviction."""
    return Explanation(
        ticker=ticker, asked_at=now, event_type=EventType.NONE,
        cause=clean_cause(f"research unavailable: {err}", fallback="research unavailable"),
        direction="none", novelty=0.0, credibility=0.0, sources=[],
        prompt_version=version, backend=backend, latency_s=round(latency, 3),
        cost_usd=round(cost, 6), nothing_found=False, error=err, dropped_sources=0,
        flags=flags)


def make_backend(name: str, settings: Any = None) -> ExplainBackend:
    """Live backend from app settings (keys loaded in code only, never printed)."""
    if name == "fake":
        return FakeBackend(payload={"nothing_found": True, "cause": "", "sources": []})
    if settings is None:
        from app.config import load_settings  # lazy: keep this module import-safe
        settings = load_settings()
    if name == "gemini":
        key = getattr(settings, "gemini_api_key", "") or ""
        if not key:
            raise BackendError("config", "no gemini key")
        return GeminiBackend(key)
    if name == "openai":
        key = getattr(settings, "openai_api_key", "") or ""
        if not key:
            raise BackendError("config", "no openai key")
        return OpenAIBackend(key)
    raise BackendError("config", f"unknown backend {name!r}")


_DEFAULT: Optional[Researcher] = None


def default_researcher() -> Researcher:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = Researcher()
    return _DEFAULT


def set_daily_cost_cap(usd: float) -> None:
    """Settable cap (``path_a.daily_cost_cap_usd``, D5) for the process-wide researcher."""
    default_researcher().ledger.set_cap(usd)


async def explain(ticker: str, move_desc: str, window_start: datetime,
                  backend: str = "gemini", *, now: Optional[datetime] = None,
                  researcher: Optional[Researcher] = None,
                  prompt_version: str = DEFAULT_EXPLAIN,
                  priority: Priority = "breaking",
                  feed: Optional[Sequence[NewsItem]] = None,
                  aliases: Sequence[str] = ()) -> Explanation:
    """Module-level entry point (spec §5A step 2). See ``Researcher.explain``."""
    r = researcher or default_researcher()
    return await r.explain(ticker, move_desc, window_start, backend, now=now,
                           prompt_version=prompt_version, priority=priority, feed=feed,
                           aliases=aliases)
