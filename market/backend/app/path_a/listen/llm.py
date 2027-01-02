"""Tiered LLM for the listeners (spec §18.6) — implements ``ports.JudgeLLM``.

* **judge**     free tier: OpenRouter ``:free`` models, best first, ``openrouter/free``
  (OpenRouter's auto-picking free router) last. Sent as OpenRouter's ``models``
  fallback array in chunks of ``FREE_CHUNK`` (3); a 429 from one chunk tries the
  next — one model being rate-limited upstream is normal for free models, not
  the tier being dead.
* **verdict**   paid tier: OpenRouter paid models, ``provider.sort = "price"`` +
  ``max_price``, only for items the judge passed.
* **free_json** a free-tier JSON call with a caller-supplied prompt (the source map).
* **why**       grounded web search (Gemini, research.py's backend) for tape-only moves;
  cited sources go through research.verify_sources (§7.3) and must be dated after
  ``since``.
* **grounded_json** the grounded → extract pair (why; source-map supplement).

No OpenRouter key → judge and verdict both run on the Gemini backend (tier
"gemini"). Neither key → every call is a failed Step "no llm".

Free tier busy (every chunk 429ed, or the account's free-per-day quota is used
up): the judge escalates to the paid tier ONCE for that item if the daily cap
allows; otherwise "free tier busy". The free tier cools off until Retry-After
(≥ 60 s; 1 h when the per-day quota is the cause).

Budget: an in-memory ``research.CostLedger`` per ET calendar day, cap =
``settings().llm.daily_cap_usd`` (read live). Every billed call reserves an
upper-bound estimate before it is sent and settles at the real cost (OpenRouter
returns ``usage.cost`` on every response). Each call is also offered to an optional
async ``record`` callable (a pa_llm_calls row); a failing recorder never matters.

Listening window (owner, 2026-12-22): with ``window_open`` given, every request —
OpenRouter free / paid, Gemini extract, grounded search — first asks it; closed →
error ``CLOSED`` and nothing is sent or billed.

Never raises out of judge / verdict / why / free_json / grounded_json. Keys never logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time as _time
from contextvars import ContextVar
from datetime import date, datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Sequence

from app.path_a import research
from app.path_a.contracts import EventType
from app.path_a.listen import prompts
from app.path_a.listen.models import BTC, DESK, RawItem, Step, StoryLine, Verdict
from app.path_a.listen.ports import WhyResult
from app.path_a.listen.settings import ListenSettings
from app.path_a.prompts import to_et

#: The flow item an LLM call is made for (set by the analyst / desk around each item)
#: — saved with the call so the page can show its prompt and response.
CURRENT_ITEM: ContextVar[Optional[str]] = ContextVar("pa_listen_item", default=None)
IO_MAX_CHARS = 4000
#: the stages routed free → paid → Gemini (the LLM pill's "fallback" counts only these)
_ROUTED_STAGES = ("listen_judge", "listen_verdict", "listen_desk")
#: The error every LLM entry point returns outside the listening window (no call sent).
CLOSED = "listening window closed"
#: The repo watch's own allowance is used up for today.
REPO_SPENT = "repo watch: today's reads are used up"
#: … and the Bitcoin listener's.
BTC_SPENT = "bitcoin: today's reads are used up"
#: How many of today's reads were used before this start is not known (yet).
READS_UNKNOWN = "today's reads could not be looked up"
#: True inside ``TieredLLM.repo_json`` / ``btc_json``: that call is under its own allowance, so the
#: listening window does not hold it. Task-local, so no other call is ever let through.
_OWN_ALLOWANCE: ContextVar[bool] = ContextVar("listen_llm_own_allowance", default=False)


def _dump(v: Any) -> str:
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(v)


def io_detail(prompt: Optional[str], response: Optional[str]) -> Optional[dict]:
    """pa_llm_calls.detail: the prompt and raw response (each ≤ 4,000 chars) and the
    flow item the call served (owner review 2026-12-22: "show me a prompt and the
    response it got"). None when there is nothing to keep."""
    item = CURRENT_ITEM.get()
    if prompt is None and response is None and item is None:
        return None
    return {"prompt": None if prompt is None else str(prompt)[:IO_MAX_CHARS],
            "response": None if response is None else str(response)[:IO_MAX_CHARS],
            "item_id": item}

log = logging.getLogger("edgelane.path_a.listen.llm")

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
REFERER = "https://facades.trade"
TITLE = "Facades Simmer"
MAX_TOKENS = 1000                    # paid tier (reasoning models think inside it)
#: free models are often reasoning models: reasoning tokens count against max_tokens,
#: so the free tier gets room to think (free = no cost). Both tiers ask for low effort.
FREE_MAX_TOKENS = 2000
REASONING = {"effort": "low", "exclude": True}
FREE_CHUNK = 3                       # models per OpenRouter request (fallback array)
FREE_COOLOFF_S = 60.0
FREE_DAILY_COOLOFF_S = 3600.0        # the account's free-per-day quota is used up
#: The free models answered nothing usable (slow, failing or unreadable): they are left
#: alone this long, so the next items do not each wait out the timeout first.
FREE_DOWN_COOLOFF_S = 300.0
#: A Gemini model that fails this many extract calls in a row is left alone: 60 s, then
#: twice as long after each failed try, up to 10 min. A timed-out call is booked at its
#: full estimate (it may have been billed), so without the pause an outage spends the
#: day's cap on calls that answer nothing (review 2026-12-24, LOW 1).
GEMINI_FAILS_TO_PAUSE = 3
GEMINI_PAUSE_S = 60.0
GEMINI_PAUSE_MAX_S = 600.0
GEMINI_PAUSED = "gemini error: paused after repeated failures"
#: A call refused with one of these never went out: it uses up no allowance.
NOT_SENT = frozenset({"no llm", "cost cap", "spend not seeded", GEMINI_PAUSED})
MAX_CONCURRENT = 4
MAX_GIST_WORDS = 20
EVENT_TYPES = frozenset(e.value for e in EventType)
CHARS_PER_TOKEN = 3.0                # conservative prompt-token estimate
GEMINI_EXTRACT_THINK = 4000          # assumed thinking for an extract-only Gemini call
SEED_WAIT_S = 15.0                   # how long a caller waits for the shared spend read
SEED_RETRY_S = 60.0                  # retry a failed spend read at most this often
#: free-tier errors not worth trying the next chunk for (our key / request is bad)
_FATAL_FREE = re.compile(r"auth|unauthor|forbidden|bad_request|invalid", re.I)
_DAILY_QUOTA = re.compile(r"per[-_ ]?day|free-models-per-day|daily", re.I)

Record = Callable[[dict], Awaitable[Any]]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ================================================================== validation

def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _number(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return None if f != f else f


def _bool(v: Any) -> Optional[bool]:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    return None


_DIR_OK = {"up": "up", "down": "down", "none": "none", "bullish": "up", "positive": "up",
           "bearish": "down", "negative": "down", "neutral": "none", "mixed": "none",
           "unclear": "none"}


def decode_json(text: Any) -> Optional[dict]:
    """Model text → dict: plain JSON, fenced JSON, or the first {...} block."""
    if isinstance(text, dict):
        return text
    d = research._decode(text)
    if d is not None:
        return d
    if isinstance(text, str):
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                d = json.loads(m.group(0))
            except ValueError:
                return None
            return d if isinstance(d, dict) else None
    return None


def parse_verdict(raw: Any, *, model: str = "", tier: str = "free") -> Optional[Verdict]:
    """Strict validation of the model's JSON into a Verdict (None = bad output).

    Required: relevant, is_new (bools), direction (up/down/none or a clear synonym),
    sentiment, materiality (numbers). Clamped: sentiment −1..1 (±10 / ±100 scales
    rescaled); materiality and confidence 0..1 (0–10 / 0–100 rescaled). gist cut to
    20 words; event_type outside the taxonomy → "other"."""
    d = decode_json(raw)
    if d is None:
        return None
    relevant, is_new = _bool(d.get("relevant")), _bool(d.get("is_new"))
    if relevant is None or is_new is None:
        return None
    direction = _DIR_OK.get(str(d.get("direction") or "").strip().lower())
    if direction is None:
        return None
    sent, mat = _number(d.get("sentiment")), _number(d.get("materiality"))
    if sent is None or mat is None:
        return None
    if 1.0 < abs(sent) <= 100.0:
        sent = sent / (10.0 if abs(sent) <= 10.0 else 100.0)
    conf = _number(d.get("confidence"))
    gist = " ".join(str(d.get("gist") or "").split()).strip().strip("\"'")
    words = gist.split(" ") if gist else []
    et = str(d.get("event_type") or "").strip().lower()
    pg = d.get("published_guess")
    pg = pg.strip()[:40] if isinstance(pg, str) and pg.strip() and \
        pg.strip().lower() not in ("null", "none", "unknown") else None
    return Verdict(
        relevant=relevant, is_new=is_new, direction=direction,          # type: ignore[arg-type]
        sentiment=round(_clamp(sent, -1.0, 1.0), 4),
        materiality=round(research.to_unit(mat)[0], 4),
        gist=" ".join(words[:MAX_GIST_WORDS]) or "(no gist)",
        event_type=et if et in EVENT_TYPES else "other",
        published_guess=pg,
        model=str(model or ""), tier=tier,                              # type: ignore[arg-type]
        confidence=round(research.to_unit(conf)[0], 4) if conf is not None else 0.0)


VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "relevant": {"type": "boolean"}, "is_new": {"type": "boolean"},
        "direction": {"type": "string", "enum": ["up", "down", "none"]},
        "sentiment": {"type": "number"}, "materiality": {"type": "number"},
        "gist": {"type": "string"},
        "event_type": {"type": "string", "enum": sorted(EVENT_TYPES)},
        "published_guess": {"type": "string"}, "confidence": {"type": "number"},
    },
}


# ================================================================== OpenRouter

class ORResult:
    __slots__ = ("text", "model", "cost_usd", "tokens")

    def __init__(self, text: str, model: str, cost_usd: Optional[float], tokens: dict):
        self.text, self.model, self.cost_usd, self.tokens = text, model, cost_usd, tokens


class OpenRouterClient:
    """One chat-completions call. Raises ``research.BackendError``; the key is
    only ever placed in the Authorization header."""

    def __init__(self, api_key: str, *, post: Optional[research.PostFn] = None,
                 sleep=asyncio.sleep):
        self._key = api_key
        self._post = post
        self._sleep = sleep

    def __repr__(self) -> str:                    # never show the key
        return "OpenRouterClient(key=***)"

    @property
    def has_key(self) -> bool:
        return bool(self._key)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
                "HTTP-Referer": REFERER, "X-Title": TITLE}

    @staticmethod
    def body(system: str, user: str, models: Sequence[str], provider: dict,
             max_tokens: int = MAX_TOKENS, reasoning: Optional[dict] = None) -> dict:
        # usage {include: true} is deprecated on chat completions: usage (incl. cost)
        # comes back on every response (OpenRouter usage-accounting docs, 2026-12).
        b = {"models": list(models),
             "messages": [{"role": "system", "content": system},
                          {"role": "user", "content": user}],
             "response_format": {"type": "json_object"},
             "temperature": 0, "max_tokens": max_tokens, "provider": provider}
        if reasoning:
            b["reasoning"] = dict(reasoning)
        return b

    async def chat(self, system: str, user: str, *, models: Sequence[str], provider: dict,
                   timeout: float, max_retries: int = 0, max_tokens: int = MAX_TOKENS,
                   reasoning: Optional[dict] = None) -> ORResult:
        if not self._key:
            raise research.BackendError("config", "no openrouter key")
        j = await research.post_json(OPENROUTER_URL, self._headers(),
                                     self.body(system, user, models, provider, max_tokens,
                                               reasoning),
                                     timeout=timeout, post=self._post, sleep=self._sleep,
                                     max_retries=max_retries)
        err = j.get("error") if isinstance(j, dict) else None
        if err:                                   # an error inside a 200 body
            code = err.get("code") if isinstance(err, dict) else None
            msg = str(err.get("message") if isinstance(err, dict) else err)[:160]
            kind = "rate_limited" if code == 429 or "rate" in msg.lower() else "http"
            raise research.BackendError(kind, f"openrouter error {code}: {msg}")
        try:
            choice = (j.get("choices") or [{}])[0]
            text = ((choice.get("message") or {}).get("content")) or ""
            finish = str(choice.get("finish_reason") or "")
        except Exception as e:                    # noqa: BLE001
            raise research.BackendError("parse", f"openrouter body: {e}") from None
        if not str(text).strip() and finish == "length":
            # a reasoning model spent every token thinking: billed, but no answer
            raise research.BackendError("parse", "out of tokens before answering")
        u = j.get("usage") or {}
        cost = _number(u.get("cost"))
        tokens = {"in": int(u.get("prompt_tokens") or 0),
                  "out": int(u.get("completion_tokens") or 0)}
        return ORResult(str(text), str(j.get("model") or ""), cost, tokens)


class _FreeBusy(Exception):
    """Every free chunk was rate-limited (internal: the judge escalates)."""


class _FreeDown(_FreeBusy):
    """No free chunk gave an answer — a timeout / 5xx / unreadable reply, not a quota
    answer. ``err`` is the last chunk's error. Callers with Gemini hand the call to
    it; it never moves a call to the paid OpenRouter tier."""

    def __init__(self, err: str):
        super().__init__(err)
        self.err = err


def chunks(models: Sequence[str], n: int = FREE_CHUNK) -> list[list[str]]:
    ms = [m for m in models if m]
    return [ms[i:i + n] for i in range(0, len(ms), n)] or [[]]


# ================================================================== tiered LLM

class Allowance:
    """The reads one caller has used today (ET), under a daily limit of its own.

    Every read that was sent is a saved call, so a restart counts today's on from there
    (owner, 2026-12-31) instead of starting again at nothing. ``count(now)`` → how many
    were saved today, None = could not be read; until it has answered once no read goes
    out: a failed look-up never hands out a fresh allowance. A day that begins while the
    engine runs begins at 0. ``count`` None = nothing is saved anywhere (tests)."""

    def __init__(self, count: Optional[Callable[[datetime], Awaitable[Optional[int]]]] = None):
        self._count = count
        self.known = count is None
        self._day: Optional[date] = None
        self._used = 0
        self._tried_at: Optional[float] = None
        self._lock = asyncio.Lock()

    def _roll(self, now: datetime) -> None:
        today = to_et(now).date()
        if self._day != today:
            self._day, self._used = today, 0

    async def ready(self, clock: Callable[[], datetime], mono: Callable[[], float]) -> bool:
        """Is today's count known? Looks it up when it is not (at most every
        ``SEED_RETRY_S``)."""
        if self.known:
            return True
        async with self._lock:
            if self.known:                       # a caller ahead of us read it
                return True
            if self._tried_at is not None and mono() - self._tried_at < SEED_RETRY_S:
                return False
            self._tried_at = mono()
            now = clock()
            try:
                n = await asyncio.wait_for(self._count(now), SEED_WAIT_S)
            except Exception:                                     # noqa: BLE001
                n = None
            if n is None:
                return False
            self._roll(now)
            self._used = max(0, int(n))
            self.known = True
            return True

    def left(self, limit: int, now: datetime) -> Optional[int]:
        """Reads left today, None while it is not known."""
        self._roll(now)
        return max(0, int(limit) - self._used) if self.known else None

    def take(self, now: datetime) -> date:
        self._roll(now)
        self._used += 1
        return self._day

    def give_back(self, day: date) -> None:
        """The read taken on ``day`` was never sent."""
        if day == self._day and self._used > 0:
            self._used -= 1


class TieredLLM:
    """``ports.JudgeLLM`` over OpenRouter (free/paid) with a Gemini fallback.

    ``settings`` is a getter so DB changes apply live. ``gemini`` is a research
    backend (``research.make_backend("gemini", app_settings)``) or None.
    ``fetch_time`` is research.fetch_published_time (None in tests = X-post ids only).
    """

    def __init__(self, *, settings: Callable[[], ListenSettings], openrouter_key: str = "",
                 gemini: Any = None, gemini_for: Optional[Callable[[str], Any]] = None,
                 post: Optional[research.PostFn] = None,
                 record: Optional[Record] = None,
                 fetch_time: Optional[research.FetchFn] = research.fetch_published_time,
                 clock: Callable[[], datetime] = _utcnow,
                 monotonic: Callable[[], float] = _time.monotonic,
                 sleep=asyncio.sleep,
                 spend_reader: Optional[Callable[[datetime], Awaitable[Optional[float]]]] = None,
                 window_open: Optional[Callable[[], bool]] = None,
                 calls_reader: Optional[Callable[[datetime, str], Awaitable[Optional[int]]]] = None):
        self._settings = settings
        # The listening window (owner, 2026-12-22): outside it no LLM call is sent at
        # all — desk, judge, verdict, why, source maps. Checked before every request.
        self._window_open = window_open
        self.refused_closed = 0
        # Restart safety (review MED 3): with a reader, billed calls (paid tier,
        # Gemini) wait until today's listen spend is read back from pa_llm_calls.
        # Free-tier calls cost nothing and never wait.
        self._spend_reader = spend_reader
        self._seeded_day: Optional[date] = None
        self._seed_tried_at: Optional[float] = None
        self._seed_lock = asyncio.Lock()          # one in-flight spend read; others wait
        self.openrouter = OpenRouterClient(openrouter_key, post=post, sleep=sleep)
        self.gemini = gemini
        # One read per headline (owner, 2026-12-24): ``gemini_for(model)`` builds the
        # backend for the cheap model named in settings (llm.read_model).
        self._gemini_for = gemini_for
        self._fast_cache: dict[str, Any] = {}
        # per Gemini model: failures in a row, the pause's end, the next pause's length
        self._gem_fails: dict[str, int] = {}
        self._gem_paused_until: dict[str, float] = {}
        self._gem_pause_s: dict[str, float] = {}
        self.gemini_paused = 0             # extract calls not sent during a pause
        self._record = record
        self._fetch = fetch_time
        self._clock = clock
        self._mono = monotonic
        self.ledger = research.CostLedger(research.CostPolicy(
            daily_cap_usd=self._cap(), reset_hour_et=0))
        #: the first headline read / final check the day's budget refused (see
        #: ``budget_refusal``): {"day", "cap", "priority", "spent", "count"}
        self._budget_refusal: Optional[dict] = None
        self._free_busy_until = 0.0
        self._sem = asyncio.Semaphore(MAX_CONCURRENT)
        # a trial rule's searches go one at a time across ALL tickers: they never hold
        # more than one of the slots above, however many moves come at once (§18.29)
        self._trial_sem = asyncio.Semaphore(1)
        self._btc_sem = asyncio.Semaphore(2)       # Bitcoin never fills the shared slots
        self._calls_day: Optional[date] = None
        self.calls_today = 0
        self.errors = 0
        self._free_down_until = 0.0        # resting after an outage (not a quota answer)
        self.free_down = 0                 # times no free model gave a usable answer
        self.last_free_error: Optional[str] = None
        # health (owner review 2026-12-22: the page showed "LLM ?"): which backend
        # answered last, and when the paid OpenRouter tier last refused the account
        self.last_ok: Optional[str] = None          # "free" | "paid" | "gemini"
        # the last judge / verdict / desk answer came from a fallback route: Gemini
        # for judge / desk (free tier busy), or OpenRouter paid for the verdict
        # (Gemini failed). Gemini answering the verdict is the design (2026-12-22).
        self.last_fallback = False
        self.last_ok_at: Optional[float] = None
        self._paid_refused_at: Optional[float] = None
        # the repo watch's own allowance (repo_json) and its refusals, and the Bitcoin
        # listener's (btc_json); ``calls_reader(now, stage)`` counts today's saved calls
        # of the stages that match
        def saved(stage: str) -> Allowance:
            return Allowance(None if calls_reader is None else lambda now: calls_reader(now, stage))
        self._repo_reads, self._btc_reads = saved("repo_*"), saved("listen_btc")
        self._btc_posts, self._btc_cases = saved("listen_btc_post"), saved("listen_btc_case")
        self.repo_refused = 0

    def _closed(self) -> Optional[str]:
        """"listening window closed" when no call may be sent now, else None. A call
        made under its own allowance (``repo_json``) is not held by the window."""
        if self._window_open is None or _OWN_ALLOWANCE.get():
            return None
        try:
            open_ = bool(self._window_open())
        except Exception:                                         # noqa: BLE001
            open_ = False
        if open_:
            return None
        self.refused_closed += 1
        return CLOSED

    def _ok(self, backend: str, stage: str = "", model: str = "") -> None:
        """Remember who answered a judge / verdict / desk call. ``why`` and grounded
        source maps always use Gemini by design — they don't make the pill say
        "fallback" (review batch 6, LOW 6)."""
        if stage and not stage.startswith(_ROUTED_STAGES):
            return
        self.last_ok, self.last_ok_at = backend, self._mono()
        fast = self._fast() if stage else None
        if fast is not None:
            # one read (2026-12-24): the cheap model answering the read / the desk is
            # the design; the bigger model or the paid tier answering is the fallback
            self.last_fallback = backend != "gemini" or model != str(getattr(fast, "model", ""))
        elif stage.startswith("listen_verdict"):
            self.last_fallback = backend == "paid"
        elif stage:
            self.last_fallback = backend == "gemini"

    def __repr__(self) -> str:
        return f"TieredLLM(openrouter={self.openrouter.has_key}, gemini={self.gemini is not None})"

    # ------------------------------------------------------------ helpers --

    def _s(self) -> ListenSettings:
        try:
            return self._settings()
        except Exception:                                         # noqa: BLE001
            return ListenSettings()

    def _cap(self) -> float:
        return float(self._s().llm.daily_cap_usd)

    def _note_refusal(self, priority: str, now: datetime, est: float = 0.0) -> None:
        """The day's budget just refused a call. Reads stop BEFORE the cap is spent —
        a headline read ("normal") at 90 % of it, and any call whose estimate would
        cross its line — so "spent >= cap" is not when the listeners go blind; this
        is (review 2026-12-28). Background work ("low": account lists, the desk's
        cheap route, trial searches) is refused from 70 % by design and is not noted.

        Noted only when the refusal also stands on SETTLED spend: other calls in
        flight hold their estimates (a grounded search about $0.20, four at once),
        which are above what they will cost — a call refused only because of those is
        allowed again a moment later, and "refused until midnight" would be untrue."""
        cap = self._cap()
        if cap <= 0 or priority == "low":
            return                        # cap 0 = the paid tier is off by setting
        settled = max(0.0, self.ledger.spent(now) - self.ledger.held(now))
        line = self.ledger.policy.threshold(priority)
        if settled < line - 1e-9 and settled + max(0.0, est) <= line + 1e-9:
            return                        # only the reservations in flight refused it
        day = self.ledger.day_key(now)
        r = self._budget_refusal
        if r is not None and r["day"] == day and r["cap"] == cap:
            r["count"] += 1
            if priority == "breaking":
                r["priority"] = "breaking"
            return
        self._budget_refusal = {"day": day, "cap": cap, "priority": priority,
                                "spent": round(settled, 4), "count": 1}

    def budget_refusal(self, now: Optional[datetime] = None) -> Optional[dict]:
        """Today's first refused headline read / final check, or None. Gone on a new
        ledger day and when the cap setting is changed (a raised cap reads again)."""
        r = self._budget_refusal
        if r is None:
            return None
        now = now or self._clock()
        if r["day"] != self.ledger.day_key(now) or r["cap"] != self._cap():
            return None
        return dict(r)

    def _count(self, now: datetime) -> None:
        d = to_et(now).date()
        if d != self._calls_day:
            self._calls_day, self.calls_today = d, 0
        self.calls_today += 1

    def free_busy(self) -> bool:
        return self._mono() < self._free_busy_until

    def _cool_free(self, seconds: float) -> None:
        if _OWN_ALLOWANCE.get():        # a repo-watch call never holds the live ones back
            return
        self._free_busy_until = max(self._free_busy_until, self._mono() + seconds)

    def _rest_free(self) -> None:
        """The free models did not answer and Gemini just did: leave them alone for
        ``FREE_DOWN_COOLOFF_S``, so the next items do not each wait out the timeout
        first. Only ever called after a Gemini answer — when Gemini cannot answer
        (cap reached, spend not seeded, failing) every item still asks the free
        models (review 2026-12-23, MED)."""
        if _OWN_ALLOWANCE.get():        # a repo-watch call never holds the live ones back
            return
        self._free_down_until = self._mono() + FREE_DOWN_COOLOFF_S
        self._cool_free(FREE_DOWN_COOLOFF_S)

    @staticmethod
    def _prompt_tokens(*texts: str) -> int:
        return int(sum(len(t) for t in texts) / CHARS_PER_TOKEN) + 50

    def _paid_estimate(self, s: ListenSettings, system: str, user: str,
                       max_tokens: int) -> float:
        tin = self._prompt_tokens(system, user)
        return round(tin * s.llm.paid_max_price_prompt / 1e6
                     + max_tokens * s.llm.paid_max_price_completion / 1e6, 6)

    def _gemini_extract_estimate(self, prompt: str, backend: Any = None) -> float:
        b = research.CallBounds(in_tokens=self._prompt_tokens(prompt), out_tokens=1024,
                                think_tokens=GEMINI_EXTRACT_THINK, searches=0)
        be = backend if backend is not None else self.gemini
        return research.upper_bound_usd(str(getattr(be, "model", "")), b, 0.0)

    @property
    def one_read(self) -> bool:
        """With Gemini a headline is read once (``verdict``). Without it the analyst
        keeps the two reads: the free models screen, the paid tier re-reads."""
        return self.gemini is not None

    def _fast(self) -> Any:
        """The cheap Gemini backend that reads every headline (settings
        ``llm.read_model``), or None: no Gemini, switched off (""), or the same model
        as the main backend."""
        if self._gemini_for is None or self.gemini is None:
            return None
        model = str(self._s().llm.read_model or "")
        if not model or model == str(getattr(self.gemini, "model", "")):
            return None
        be = self._fast_cache.get(model)
        if be is None:
            try:
                be = self._gemini_for(model)
            except Exception as e:                                # noqa: BLE001
                log.warning("listen: read model %s not built: %s", model, type(e).__name__)
                return None
            self._fast_cache = {model: be}
        return be

    def _gemini_grounded_estimate(self) -> float:
        b = getattr(self.gemini, "bounds", None) or research.GeminiBackend.BOUNDS
        return research.upper_bound_usd(str(getattr(self.gemini, "model", "")), b,
                                        float(getattr(self.gemini, "search_usd",
                                                      research.GEMINI_SEARCH_USD)))

    async def _rec(self, row: dict) -> None:
        if self._record is None:
            return
        try:
            await self._record(row)
        except Exception:                                         # noqa: BLE001
            pass

    def _row(self, *, ticker: str, stage: str, priority: str, backend: str, model: str,
             tokens: dict, searches: int, cost: float, latency: float,
             error: Optional[str], prompt: Optional[str] = None,
             response: Optional[str] = None) -> dict:
        return {"ts": self._clock().isoformat(), "ticker": ticker, "stage": stage,
                "priority": priority, "prompt_version": prompts.PROMPT_VERSION,
                "backend": backend, "model": model, "tokens": tokens, "searches": searches,
                "cost_usd": round(cost, 6), "latency_s": round(latency, 3), "error": error,
                "detail": io_detail(prompt, response)}

    def _step(self, name: str, ok: Optional[bool], reason: str, *, data: Optional[dict] = None,
              cost: float = 0.0, latency: Optional[float] = None) -> Step:
        return Step(name=name, ok=ok, reason=reason, at=self._clock(), data=data or {},
                    cost_usd=round(cost, 6),
                    latency_s=None if latency is None else round(latency, 3))

    # --------------------------------------------------- OpenRouter (raw) --

    async def _billed_gate(self) -> Optional[str]:
        """None when billed calls may go out; else the refusal reason.

        One shared spend read per ET day: concurrent callers (start-up, ET midnight)
        wait for the one read in flight (≤ SEED_WAIT_S) instead of failing."""
        if self._spend_reader is None:
            return None
        if self._seeded_day == to_et(self._clock()).date():
            return None
        try:
            await asyncio.wait_for(self._seed_lock.acquire(), SEED_WAIT_S)
        except asyncio.TimeoutError:
            return "spend not seeded"
        try:
            return await self._seed_once()
        finally:
            self._seed_lock.release()

    async def _seed_once(self) -> Optional[str]:
        now = self._clock()
        today = to_et(now).date()
        if self._seeded_day == today:            # a caller ahead of us seeded it
            return None
        t = self._mono()
        if self._seed_tried_at is not None and t - self._seed_tried_at < SEED_RETRY_S:
            return "spend not seeded"
        self._seed_tried_at = t
        try:
            spent = await asyncio.wait_for(self._spend_reader(now), SEED_WAIT_S)
        except Exception:                                         # noqa: BLE001
            spent = None
        if spent is None:
            return "spend not seeded"
        self.seed_spend(spent)
        self._seeded_day = today
        return None

    async def _or_once(self, tier: str, models: Sequence[str], system: str, user: str, *,
                       ticker: str, stage: str, priority: str, timeout: float,
                       max_tokens: int) -> tuple[Optional[ORResult], Optional[str], float]:
        """One request. → (result|None, error|None, cost). Raises BackendError
        ``rate_limited`` (free tier only) so the caller can try the next chunk."""
        s = self._s()
        now = self._clock()
        self.ledger.set_cap(s.llm.daily_cap_usd)
        if tier == "free":
            est = 0.0
            provider = {"data_collection": s.llm.data_collection, "sort": "price"}
        else:
            est = self._paid_estimate(s, system, user, max_tokens)
            provider = {"data_collection": s.llm.data_collection, "sort": "price",
                        "max_price": {"prompt": s.llm.paid_max_price_prompt,
                                      "completion": s.llm.paid_max_price_completion}}
        closed = self._closed()
        if closed is not None:
            return None, closed, 0.0
        token: Optional[int] = None
        if tier != "free":                        # free models cost nothing: never capped
            gate = await self._billed_gate()
            if gate is not None:
                return None, gate, 0.0
            token = self.ledger.reserve(priority, now, est)
            if token is None:
                self._note_refusal(priority, now, est)
                return None, "cost cap", 0.0
        t0 = self._mono()
        self._count(now)
        label = f"{tier}:{models[0] if models else '?'}"
        try:
            async with self._sem:
                r = await asyncio.wait_for(
                    self.openrouter.chat(system, user, models=models, provider=provider,
                                         timeout=timeout,
                                         max_tokens=(max(max_tokens, FREE_MAX_TOKENS)
                                                     if tier == "free" else max_tokens),
                                         reasoning=REASONING,
                                         max_retries=0 if tier == "free" else 1),
                    timeout + 5.0)
        except research.BackendError as e:
            billed = est if e.maybe_billed else 0.0
            self.ledger.settle(token, billed, self._clock())
            self.errors += 1
            await self._rec(self._row(ticker=ticker, stage=stage, priority=priority,
                                      backend="openrouter", model=label, tokens={}, searches=0,
                                      cost=billed, latency=self._mono() - t0, error=e.kind,
                                      prompt=f"{system}\n\n{user}", response=f"error: {e.kind}"))
            if tier == "free" and e.kind == "rate_limited":
                raise
            code = re.match(r"HTTP (\d{3})", e.detail or "")
            tag = {"400": " (bad_request)", "401": " (auth)", "402": " (auth)",
                   "403": " (auth)"}.get(code.group(1) if code else "", "")
            return None, f"{tier} tier error: {e.kind}{tag}", billed
        except asyncio.TimeoutError:
            self.ledger.settle(token, est, self._clock())
            self.errors += 1
            await self._rec(self._row(ticker=ticker, stage=stage, priority=priority,
                                      backend="openrouter", model=label, tokens={}, searches=0,
                                      cost=est, latency=self._mono() - t0, error="timeout",
                                      prompt=f"{system}\n\n{user}", response="error: timeout"))
            return None, f"{tier} tier error: timeout", est
        cost = r.cost_usd if r.cost_usd is not None else est
        self.ledger.settle(token, cost, self._clock())
        self._ok(tier, stage)
        await self._rec(self._row(ticker=ticker, stage=stage, priority=priority,
                                  backend="openrouter", model=r.model, tokens=r.tokens,
                                  searches=0, cost=cost, latency=self._mono() - t0, error=None,
                                  prompt=f"{system}\n\n{user}", response=r.text))
        return r, None, cost

    async def _or_raw(self, tier: str, system: str, user: str, *, ticker: str, stage: str,
                      priority: str, timeout: Optional[float] = None,
                      max_tokens: int = MAX_TOKENS
                      ) -> tuple[Optional[ORResult], Optional[str], float]:
        """Free tier: chunk by chunk, a 429 tries the next chunk; every chunk 429 →
        raises _FreeBusy (and cools the tier off). Paid tier: one request."""
        closed = self._closed()
        if closed is not None:
            return None, closed, 0.0
        s = self._s()
        if tier == "paid":
            return await self._or_once("paid", list(s.llm.paid_models), system, user,
                                       ticker=ticker, stage=stage, priority=priority,
                                       timeout=timeout or s.llm.paid_timeout_s,
                                       max_tokens=max_tokens)
        cost_sum = 0.0
        last_err: Optional[str] = None
        for group in chunks(s.llm.free_models):
            if self.free_busy():                  # also set while this call was waiting
                raise _FreeBusy()
            try:
                r, err, cost = await self._or_once(
                    "free", group, system, user, ticker=ticker, stage=stage,
                    priority=priority, timeout=timeout or s.llm.free_timeout_s,
                    max_tokens=max_tokens)
            except research.BackendError as e:
                if _DAILY_QUOTA.search(e.detail or ""):
                    self._cool_free(max(FREE_DAILY_COOLOFF_S, float(e.retry_after or 0)))
                    raise _FreeBusy() from None
                continue                          # this chunk is rate-limited: next one
            cost_sum += cost
            if r is None and err and err != CLOSED and not _FATAL_FREE.search(err):
                last_err = err                    # timeout / 5xx: the next chunk may answer
                continue
            return r, err, cost_sum
        if last_err is not None:
            # No chunk answered (a timeout / 5xx / unreadable reply, not a quota
            # answer). The free tier is a saving, never the reason a call goes
            # unanswered (2026-12-23: its models timed out all morning and 19 news
            # items ended "error" unjudged): callers hand the call to Gemini, and rest
            # the free tier once Gemini has answered (``_rest_free``).
            self.free_down += 1
            self.last_free_error = last_err
            raise _FreeDown(last_err)
        self._cool_free(FREE_COOLOFF_S)
        raise _FreeBusy()

    # ------------------------------------------------------- one Gemini call

    async def _gemini_extract(self, prompt: str, schema: dict, *, ticker: str, stage: str,
                              priority: str, backend: Any = None,
                              timeout_s: Optional[float] = None
                              ) -> tuple[Any, Optional[str], float, str]:
        """→ (raw extract data|None, error|None, cost, model). ``backend``: another
        Gemini backend than the main one (the cheap read model)."""
        be = backend if backend is not None else self.gemini
        if be is None:
            return None, "no llm", 0.0, ""
        model = str(getattr(be, "model", "gemini"))
        closed = self._closed()
        if closed is not None:
            return None, closed, 0.0, model
        gate = await self._billed_gate()
        if gate is not None:
            return None, gate, 0.0, model
        if self._mono() < self._gem_paused_until.get(model, 0.0):
            self.gemini_paused += 1                # not sent, not billed
            return None, GEMINI_PAUSED, 0.0, model
        s = self._s()
        now = self._clock()
        self.ledger.set_cap(s.llm.daily_cap_usd)
        est = self._gemini_extract_estimate(prompt, be)
        token = self.ledger.reserve(priority, now, est)
        if token is None:
            self._note_refusal(priority, now, est)
            return None, "cost cap", 0.0, model
        t0 = self._mono()
        sent = t0
        try:
            async with self._sem:
                # a pause that began while this call waited its turn holds it too
                if self._mono() < self._gem_paused_until.get(model, 0.0):
                    self.ledger.settle(token, 0.0, self._clock())
                    self.gemini_paused += 1
                    return None, GEMINI_PAUSED, 0.0, model
                sent = self._mono()
                self._count(now)
                ex = await asyncio.wait_for(
                    be.extract(prompt, schema),
                    timeout_s if timeout_s is not None else s.llm.paid_timeout_s + 5.0)
        except Exception as e:                                    # noqa: BLE001
            kind = e.kind if isinstance(e, research.BackendError) else (
                "timeout" if isinstance(e, asyncio.TimeoutError) else type(e).__name__)
            billed = est if (not isinstance(e, research.BackendError) or e.maybe_billed) else 0.0
            self.ledger.settle(token, billed, self._clock())
            self.errors += 1
            self._gemini_failed(model, sent)
            await self._rec(self._row(ticker=ticker, stage=stage, priority=priority,
                                      backend="gemini", model=model, tokens={}, searches=0,
                                      cost=billed, latency=self._mono() - t0, error=kind,
                                      prompt=prompt, response=f"error: {kind}"))
            return None, f"gemini error: {kind}", billed, model
        cost = research.call_cost_usd(model, ex.tokens or {})
        self.ledger.settle(token, cost, self._clock())
        if not _OWN_ALLOWANCE.get():                   # (a repo-watch call leaves these alone)
            self._gem_fails.pop(model, None)           # it answers: no pause, start over
            self._gem_pause_s.pop(model, None)
            self._gem_paused_until.pop(model, None)
        self._ok("gemini", stage, model)
        await self._rec(self._row(ticker=ticker, stage=stage, priority=priority,
                                  backend="gemini", model=model, tokens=ex.tokens or {},
                                  searches=0, cost=cost, latency=self._mono() - t0, error=None,
                                  prompt=prompt, response=_dump(ex.data)))
        return ex.data, None, cost, model

    def _gemini_failed(self, model: str, sent: float) -> None:
        """Count a failed extract call sent at ``sent``; from the third in a row the
        model is paused, and a failed try after a pause doubles the next one.

        Only a call sent after the last pause ended is a new try. Calls already out
        when a pause began (a burst of headlines) fail too, but they say nothing new:
        counting them turned one blip into a 10-minute pause (review 2026-12-24).

        A repo-watch call (``repo_json``) obeys a pause but never counts toward one and
        never lengthens one: an awkward repository must not hold back the reading of a
        live headline (review 2026-12-27)."""
        if _OWN_ALLOWANCE.get():
            return
        if sent < self._gem_paused_until.get(model, 0.0):
            return
        n = self._gem_fails.get(model, 0) + 1
        self._gem_fails[model] = n
        if n < GEMINI_FAILS_TO_PAUSE:
            return
        pause = self._gem_pause_s.get(model, GEMINI_PAUSE_S)
        self._gem_paused_until[model] = self._mono() + pause
        self._gem_pause_s[model] = min(GEMINI_PAUSE_MAX_S, pause * 2)
        log.warning("listen: %s failed %d extract calls in a row, paused %.0f s",
                    model, n, pause)

    # ------------------------------------------------------------- JudgeLLM

    def _to_verdict(self, name: str, raw: Any, model: str, tier: str, err: Optional[str],
                    cost: float, t0: float, extra: Optional[dict] = None
                    ) -> tuple[Optional[Verdict], Step]:
        data = {"tier": tier, "model": model, "prompt_version": prompts.PROMPT_VERSION,
                **(extra or {})}
        lat = self._mono() - t0
        if err is not None:
            return None, self._step(name, False, err, data=data, cost=cost, latency=lat)
        v = parse_verdict(raw, model=model, tier=tier)
        if v is None:
            self.errors += 1
            return None, self._step(name, False, "bad llm output", data=data, cost=cost,
                                    latency=lat)
        return v, self._step(name, True, f"{v.direction} s={v.sentiment:+.2f} "
                                         f"m={v.materiality:.2f}: {v.gist}",
                             data=data, cost=cost, latency=lat)

    async def _gemini_verdict(self, name: str, system: str, user: str, *, ticker: str,
                              stage: str, priority: str, t0: float
                              ) -> tuple[Optional[Verdict], Step]:
        raw, err, cost, model = await self._gemini_extract(
            f"{system}\n\n{user}", VERDICT_SCHEMA, ticker=ticker, stage=stage,
            priority=priority)
        return self._to_verdict(name, raw, model, "gemini", err, cost, t0)

    def _paid_unusable(self, err: Optional[str]) -> bool:
        """The paid OpenRouter tier refused for the account, not the call (402 no
        credits / 401-403 auth): Gemini answers instead, under the same daily cap —
        an account with no OpenRouter credits otherwise goes deaf after the free
        tier's 50 calls a day (replay, 2026-12-22)."""
        bad = (self.gemini is not None and bool(err)
               and ("(auth)" in err or "402" in err or "credits" in err.lower()))
        if bad:
            self._paid_refused_at = self._mono()
        return bad

    async def judge(self, ticker: str, company: str, item: RawItem,
                    story: Sequence[StoryLine], now: datetime) -> tuple[Optional[Verdict], Step]:
        t0 = self._mono()
        try:
            system, user = prompts.judge_prompt(ticker, company, item, story, now)
            if not self.openrouter.has_key:
                return await self._gemini_verdict("judge", system, user, ticker=ticker,
                                                  stage="listen_judge", priority="normal",
                                                  t0=t0)
            down = False                          # the free models did not answer at all
            try:
                r, err, cost = await self._or_raw("free", system, user, ticker=ticker,
                                                  stage="listen_judge", priority="normal")
                v, step = self._to_verdict("judge", r.text if r else None,
                                           r.model if r else "", "free", err, cost, t0)
                if v is not None or err == CLOSED or self.gemini is None:
                    return v, step
                # an account error or an answer that cannot be read: Gemini judges it
            except _FreeDown as e:
                if self.gemini is None:           # nothing else to ask: a failed step,
                    return self._to_verdict(      # never the paid tier (review LOW 10)
                        "judge", None, "", "free", e.err, 0.0, t0)
                down = True
            except _FreeBusy:
                pass
            # no usable free answer → Gemini direct (free-vs-paid comparison,
            # 2026-12-22). The OpenRouter paid tier only when every free model is
            # rate-limited and there is no Gemini.
            if self.gemini is not None:
                v, step = await self._gemini_verdict("judge", system, user, ticker=ticker,
                                                     stage="listen_judge_escalated",
                                                     priority="normal", t0=t0)
                if down and v is not None:
                    self._rest_free()
                return v, step
            r, err, cost = await self._or_raw("paid", system, user, ticker=ticker,
                                              stage="listen_judge_escalated", priority="normal")
            if err == "cost cap" and self._cap() <= 0:
                # the paid tier is switched off (cap 0): the free tier being busy is the
                # whole reason. A used-up budget keeps its own reason (owner, 2026-12-28)
                err = "free tier busy"
            return self._to_verdict("judge", r.text if r else None, r.model if r else "",
                                    "paid", err, cost, t0, {"escalated": True})
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            log.warning("listen judge failed: %s", type(e).__name__)
            return None, self._step("judge", False, f"error: {type(e).__name__}",
                                    latency=self._mono() - t0)

    async def verdict(self, ticker: str, company: str, item: RawItem,
                      story: Sequence[StoryLine], related: Sequence[RawItem],
                      now: datetime) -> tuple[Optional[Verdict], Step]:
        t0 = self._mono()
        try:
            system, user = prompts.verdict_prompt(ticker, company, item, story, related, now)
            fast = self._fast()
            if fast is not None:
                # The one read of a headline (owner, 2026-12-24): the cheap model. Only
                # a failed or unreadable answer goes on to the bigger model below; the
                # closed window, the cap or an unread spend would stop that one too.
                # "normal": like the first read it replaces, it leaves the last share
                # of the day's cap to the reason search for volume moves.
                raw, ferr, fcost, fmodel = await self._gemini_extract(
                    f"{system}\n\n{user}", VERDICT_SCHEMA, ticker=ticker,
                    stage="listen_verdict", priority="normal", backend=fast,
                    timeout_s=self._s().llm.read_timeout_s)
                if ferr is None and parse_verdict(raw, model=fmodel, tier="gemini") is not None:
                    return self._to_verdict("verdict", raw, fmodel, "gemini", None, fcost, t0)
                if ferr is not None and not ferr.startswith("gemini error"):
                    return self._to_verdict("verdict", raw, fmodel, "gemini", ferr, fcost, t0)
                v, st = await self._verdict_main(system, user, ticker, t0)
                st.cost_usd = round((st.cost_usd or 0.0) + fcost, 6)
                st.data = {**(st.data or {}), "fallback_from": fmodel}
                return v, st
            return await self._verdict_main(system, user, ticker, t0)
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            log.warning("listen verdict failed: %s", type(e).__name__)
            return None, self._step("verdict", False, f"error: {type(e).__name__}",
                                    latency=self._mono() - t0)

    async def _verdict_main(self, system: str, user: str, ticker: str, t0: float
                            ) -> tuple[Optional[Verdict], Step]:
        """The bigger model's read: the only read when there is no cheap model, and
        the fallback when the cheap one failed."""
        try:
            # Gemini 3.8 Flash direct first — the best judgement in the free-vs-paid
            # comparison (2026-12-22). OpenRouter paid only when Gemini fails (an
            # error or unreadable output), never on the cap or the closed window.
            gerr: Optional[str] = "no llm"
            if self.gemini is not None:
                raw, gerr, gcost, gmodel = await self._gemini_extract(
                    f"{system}\n\n{user}", VERDICT_SCHEMA, ticker=ticker,
                    stage="listen_verdict", priority="breaking")
                if gerr is None and parse_verdict(raw, model=gmodel, tier="gemini") is not None:
                    return self._to_verdict("verdict", raw, gmodel, "gemini", None, gcost, t0)
                if gerr is not None and not gerr.startswith("gemini error") or \
                        not self.openrouter.has_key:
                    return self._to_verdict("verdict", raw, gmodel, "gemini", gerr, gcost, t0)
            if not self.openrouter.has_key:
                return None, self._step("verdict", False, gerr or "no llm",
                                        latency=self._mono() - t0)
            r, err, cost = await self._or_raw("paid", system, user, ticker=ticker,
                                              stage="listen_verdict", priority="breaking")
            if r is None:
                self._paid_unusable(err)
            return self._to_verdict("verdict", r.text if r else None, r.model if r else "",
                                    "paid", err, cost, t0,
                                    {"fallback": True} if self.gemini is not None else None)
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            log.warning("listen verdict failed: %s", type(e).__name__)
            return None, self._step("verdict", False, f"error: {type(e).__name__}",
                                    latency=self._mono() - t0)

    # ---------------------------------------------------- free-tier JSON --

    async def free_json(self, ticker: str, system: str, user: str, *, stage: str,
                        priority: str = "low", max_tokens: int = 1200
                        ) -> tuple[Optional[dict], Optional[str], str]:
        """A free-tier JSON call (never escalates to paid). → (data|None, error|None,
        model). No OpenRouter key → (None, "no openrouter key", "")."""
        if not self.openrouter.has_key:
            return None, "no openrouter key", ""
        try:
            s = self._s()
            r, err, _ = await self._or_raw("free", system, user, ticker=ticker, stage=stage,
                                           priority=priority,
                                           timeout=max(s.llm.free_timeout_s,
                                                       s.llm.paid_timeout_s),
                                           max_tokens=max_tokens)
        except _FreeDown as e:
            return None, e.err, ""
        except _FreeBusy:
            return None, "free tier busy", ""
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            return None, f"error: {type(e).__name__}", ""
        if r is None:
            return None, err or "no answer", ""
        d = decode_json(r.text)
        if d is None:
            self.errors += 1
            return None, "bad llm output", r.model
        return d, None, r.model

    async def desk_json(self, ticker: str, system: str, user: str, schema: dict, *,
                        stage: str, max_tokens: int = 1200
                        ) -> tuple[Optional[dict], Optional[str], str, str, float]:
        """The market desk's triage: the free tier, else (no OpenRouter key / free tier
        busy) Gemini under the daily cap. Never the paid OpenRouter tier.
        With a cheap read model (owner, 2026-12-24) that model does the triage, the
        bigger Gemini model is its fallback, and the free tier is not asked.
        → (data|None, error|None, model, tier, cost)."""
        fast = self._fast()
        if fast is not None:
            prompt = f"{system}\n\n{user}"
            raw, ferr, fcost, fmodel = await self._gemini_extract(
                prompt, schema, ticker=ticker, stage=stage, priority="low", backend=fast,
                timeout_s=self._s().llm.read_timeout_s)
            if ferr is None and isinstance(raw, str):
                raw = decode_json(raw)
            if ferr is None and isinstance(raw, dict):
                return raw, None, fmodel, "gemini", fcost
            if ferr is not None and not ferr.startswith("gemini error"):
                return None, ferr, fmodel, "gemini", fcost     # closed window / cap
            raw, gerr, cost, gmodel = await self._gemini_extract(
                prompt, schema, ticker=ticker, stage=stage, priority="low")
            if gerr is None and isinstance(raw, str):
                raw = decode_json(raw)
            cost = round(cost + fcost, 6)
            if gerr is None and isinstance(raw, dict):
                return raw, None, gmodel, "gemini", cost
            return None, gerr or "bad llm output", gmodel, "gemini", cost
        data, err, model = await self.free_json(ticker, system, user, stage=stage,
                                                priority="low", max_tokens=max_tokens)
        if data is not None:
            return data, None, model, "free", 0.0
        # any free-tier miss (no key, busy, slow, failing, an unreadable answer) —
        # the triage is still done; only our own closed window ends it here
        if err != CLOSED and self.gemini is not None:
            raw, gerr, cost, gmodel = await self._gemini_extract(
                f"{system}\n\n{user}", schema, ticker=ticker, stage=stage, priority="low")
            if gerr is None and isinstance(raw, str):
                raw = decode_json(raw)          # Gemini's extract hands back JSON text
            if gerr is None and isinstance(raw, dict):
                if err and err.startswith("free tier error") and not _FATAL_FREE.search(err):
                    self._rest_free()             # an outage, and Gemini answered
                return raw, None, gmodel, "gemini", cost
            return None, gerr or "bad llm output", gmodel, "gemini", cost
        return None, err, model, "free", 0.0

    # ------------------------------------------------ the repo watch's allowance

    def repo_calls_left(self) -> Optional[int]:
        """How many repo-watch calls are left today (ET); None = not known yet."""
        return self._repo_reads.left(self._s().repos.reads_daily, self._clock())

    async def repo_ready(self) -> bool:
        """Is it known how many repo-watch calls today has had?"""
        return await self._repo_reads.ready(self._clock, self._mono)

    async def repo_json(self, system: str, user: str, schema: dict, *, stage: str,
                        main: bool = False
                        ) -> tuple[Optional[dict], str, Optional[str], float]:
        """One call for the repo watch (spec "Future listeners", FL-1) → (data|None,
        model, error|None, cost).

        The repo watch runs round the clock, so its calls are the one exception to "no
        LLM call outside the listening window" (owner, 2026-12-27) — under an allowance
        of their own, ``repos.reads_daily`` reads per ET day (``Allowance``). A read is
        one call of this function; it can make more than one model request when the first
        model fails and the next one answers. After a restart each saved request counts
        as a read, so the count can come out high; low only when a call was not saved.
        Its failures leave the live calls' pauses and busy marks alone. Everything else still applies: the daily
        cost cap, the ledger, the pauses. ``main``: the main Gemini model (the
        verdict); else the desk's route (``desk_json``) — the cheap read model when one
        is configured, otherwise the free tier and then Gemini."""
        if not await self.repo_ready():
            return None, "", READS_UNKNOWN, 0.0
        if not self.repo_calls_left():
            self.repo_refused += 1
            return None, "", REPO_SPENT, 0.0
        self._repo_reads.take(self._clock())
        token = _OWN_ALLOWANCE.set(True)
        try:
            if main:
                raw, err, cost, model = await self._gemini_extract(
                    f"{system}\n\n{user}", schema, ticker=DESK, stage=stage, priority="low")
                if err is None and isinstance(raw, str):
                    raw = decode_json(raw)
                if err is None and not isinstance(raw, dict):
                    err = "bad llm output"
                return (raw if err is None else None), model, err, cost
            data, err, model, _tier, cost = await self.desk_json(
                DESK, system, user, schema, stage=stage, max_tokens=700)
            return data, model, err, cost
        finally:
            _OWN_ALLOWANCE.reset(token)

    def btc_calls_left(self) -> Optional[int]:
        """How many Bitcoin reads are left today (ET); None = not known yet."""
        return self._btc_reads.left(self._s().btc.reads_daily, self._clock())

    async def btc_ready(self) -> bool:
        """Is it known how many Bitcoin reads today has had?"""
        return await self._btc_reads.ready(self._clock, self._mono)

    async def btc_json(self, system: str, user: str, schema: dict
                       ) -> tuple[Optional[dict], str, Optional[str], float]:
        """One read for the Bitcoin listener (FL-3) → (data|None, model, error|None,
        cost). Bitcoin trades round the clock, so like the repo watch's calls these are
        not held by the listening window (owner, 2026-12-31), under an allowance of
        their own: ``btc.reads_daily`` per ET day (``Allowance``). The daily cost cap, the
        ledger and the pauses apply; a refusal by one of those uses up no read."""
        if not await self.btc_ready():
            return None, "", READS_UNKNOWN, 0.0
        if not self.btc_calls_left():
            return None, "", BTC_SPENT, 0.0
        day = self._btc_reads.take(self._clock())
        token = _OWN_ALLOWANCE.set(True)
        try:
            async with self._btc_sem:
                raw, err, cost, model = await self._gemini_extract(
                    f"{system}\n\n{user}", schema, ticker=BTC, stage="listen_btc", priority="low")
        finally:
            _OWN_ALLOWANCE.reset(token)
        if err in NOT_SENT:
            self._btc_reads.give_back(day)
        if err is None and isinstance(raw, str):
            raw = decode_json(raw)
        if err is None and not isinstance(raw, dict):
            err = "bad llm output"
        return (raw if err is None else None), model, err, cost

    async def btc_post_json(self, system: str, user: str, schema: dict,
                            usable: Callable[[dict], bool] = bool) -> tuple[Optional[dict], str, Optional[str], float]:
        """One call that reads the posts waiting for Bitcoin, by a free model (owner,
        2027-01-01), else, when none answers with something ``usable``, by the cheap one (the
        desk's route; its own stage: after a restart only what was paid for is counted), at any hour, ``btc.posts_daily`` a day → (data|None, model, error|None, cost)."""
        day, err = await self._btc_take(self._btc_posts, self._s().btc.posts_daily)
        if err is not None:
            return None, "", err, 0.0
        token = _OWN_ALLOWANCE.set(True)
        try:
            async with self._btc_sem:
                data, err, model = await self.free_json(
                    BTC, system, user, stage="listen_btc_post_free", max_tokens=3000)
                cost = 0.0
                if data is None or not usable(data):
                    data, err, model, _tier, cost = await self.desk_json(
                        BTC, system, user, schema, stage="listen_btc_post", max_tokens=3000)
        finally:
            _OWN_ALLOWANCE.reset(token)
        if err in NOT_SENT and not cost:           # (the cheap model may have been asked first)
            self._btc_posts.give_back(day)
        return data, model, err, cost

    async def btc_case_json(self, prompt: str,
                            extract_of: Callable[[str, Sequence[tuple[str, str]]], str],
                            schema: dict) -> tuple[Optional[dict], Optional[str], float]:
        """One case for Bitcoin: a web search, then the answer as JSON, at any hour,
        ``btc.cases_daily`` a day → (data|None, error|None, cost)."""
        day, err = await self._btc_take(self._btc_cases, self._s().btc.cases_daily)
        if err is not None:
            return None, err, 0.0
        token = _OWN_ALLOWANCE.set(True)
        try:
            async with self._btc_sem:
                data, err, cost, _ = await self.grounded_json(
                    BTC, prompt, extract_of, schema, stage="listen_btc_case", priority="low")
        finally:
            _OWN_ALLOWANCE.reset(token)
        if err in NOT_SENT or (err is not None and err.startswith("gemini error") and not cost):
            self._btc_cases.give_back(day)         # refused before anything was billed
        return data, err, cost

    async def _btc_take(self, a: Allowance, limit: int) -> tuple[Optional[date], Optional[str]]:
        if not await a.ready(self._clock, self._mono):
            return None, READS_UNKNOWN
        if not a.left(limit, self._clock()):
            return None, BTC_SPENT
        return a.take(self._clock()), None

    def btc_left(self) -> dict:
        """Posts and cases left today; None = not known yet."""
        s, now = self._s().btc, self._clock()
        return {"posts": self._btc_posts.left(s.posts_daily, now),
                "cases": self._btc_cases.left(s.cases_daily, now)}

    def seed_spend(self, usd: Optional[float]) -> float:
        """Raise today's ledger spend to at least ``usd`` (the listen spend already in
        pa_llm_calls), so a restart doesn't reset the daily cap. Idempotent; never
        lowers it. → today's spend."""
        now = self._clock()
        try:
            want = max(0.0, float(usd or 0.0))
        except (TypeError, ValueError):
            want = 0.0
        have = self.ledger.spent(now)
        if want > have:
            self.ledger.add(want - have, now)
        return self.ledger.spent(now)

    # ------------------------------------------------------------ grounded

    async def grounded_json(self, ticker: str, prompt: str,
                            extract_prompt_of: Callable[[str, Sequence[tuple[str, str]]], str],
                            schema: dict, *, stage: str, priority: str = "low"
                            ) -> tuple[Optional[dict], Optional[str], float, list]:
        """Grounded search → strict extract. → (data|None, error|None, cost, grounding)."""
        if self.gemini is None:
            return None, "no llm", 0.0, []
        closed = self._closed()
        if closed is not None:
            return None, closed, 0.0, []
        gate = await self._billed_gate()
        if gate is not None:
            return None, gate, 0.0, []
        try:
            s = self._s()
            now = self._clock()
            self.ledger.set_cap(s.llm.daily_cap_usd)
            est = self._gemini_grounded_estimate()
            token = self.ledger.reserve(priority, now, est)
            if token is None:
                self._note_refusal(priority, now, est)
                return None, "cost cap", 0.0, []
            model = str(getattr(self.gemini, "model", "gemini"))
            t0 = self._mono()
            self._count(now)
            cost, searches, tokens, sent = 0.0, 0, {}, False
            try:
                async with self._sem:
                    sent = True
                    note = await asyncio.wait_for(self.gemini.grounded(prompt),
                                                  s.llm.paid_timeout_s + 20.0)
                    searches = int(note.searches or 0)
                    tokens = dict(note.tokens or {})
                    cost = research.call_cost_usd(
                        model, tokens, searches=searches,
                        search_usd=float(getattr(self.gemini, "search_usd", 0.0)))
                    ex = await asyncio.wait_for(
                        self.gemini.extract(extract_prompt_of(note.text, note.grounding),
                                            schema),
                        s.llm.paid_timeout_s + 5.0)
                    cost += research.call_cost_usd(model, ex.tokens or {})
            except Exception as e:                                # noqa: BLE001
                kind = e.kind if isinstance(e, research.BackendError) else (
                    "timeout" if isinstance(e, asyncio.TimeoutError) else type(e).__name__)
                maybe = (not isinstance(e, research.BackendError)) or e.maybe_billed
                billed = max(cost, est if (sent and maybe) else 0.0)
                self.ledger.settle(token, billed, self._clock())
                self.errors += 1
                await self._rec(self._row(ticker=ticker, stage=stage, priority=priority,
                                          backend="gemini", model=model, tokens=tokens,
                                          searches=searches, cost=billed,
                                          latency=self._mono() - t0, error=kind,
                                          prompt=prompt, response=f"error: {kind}"))
                return None, f"gemini error: {kind}", billed, []
            self.ledger.settle(token, cost, self._clock())
            self._ok("gemini", stage)
            data = decode_json(ex.data)
            await self._rec(self._row(ticker=ticker, stage=stage, priority=priority,
                                      backend="gemini", model=model, tokens=tokens,
                                      searches=searches, cost=cost, latency=self._mono() - t0,
                                      error=None if data is not None else "bad output",
                                      prompt=prompt, response=f"{note.text}\n\n--- extract ---\n{_dump(ex.data)}"))
            if data is None:
                self.errors += 1
                return None, "bad llm output", cost, list(note.grounding)
            return data, None, cost, list(note.grounding)
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            log.warning("listen grounded call failed: %s", type(e).__name__)
            return None, f"error: {type(e).__name__}", 0.0, []

    async def why_trial(self, ticker: str, company: str, move_desc: str, since: datetime,
                        now: datetime) -> WhyResult:
        """The same reason search for a trial rule (§18.29): priority "low", so it never
        takes the share of the day's cap kept for a live move's search; its own stage in
        the cost ledger; and one at a time across all tickers, so a market-wide move
        cannot fill the slots the live headline reads need."""
        async with self._trial_sem:
            return await self.why(ticker, company, move_desc, since, now,
                                  priority="low", stage="listen_trial_why")

    async def why(self, ticker: str, company: str, move_desc: str, since: datetime,
                  now: datetime, *, priority: str = "breaking",
                  stage: str = "listen_why") -> WhyResult:
        t0 = self._mono()
        try:
            data, err, cost, _ = await self.grounded_json(
                ticker, prompts.why_prompt(ticker, company, move_desc, since, now),
                prompts.why_extract_prompt, prompts.WHY_SCHEMA, stage=stage,
                priority=priority)
            if data is None:
                return WhyResult(None, self._step("verdict", False, err or "no answer",
                                                  data={"kind": "why"}, cost=cost,
                                                  latency=self._mono() - t0))
            raw = []
            for src in (data.get("sources") or [])[:10]:
                if not isinstance(src, dict) or not str(src.get("url") or "").startswith("http"):
                    continue
                pd = research.parse_dt(str(src.get("published_at") or ""))
                raw.append(research.RawSource(
                    url=str(src["url"])[:500], publisher=str(src.get("publisher") or "")[:80],
                    claimed=pd[0] if pd else None, claimed_precise=bool(pd and pd[1]),
                    quote=str(src.get("quote") or "")[:300]))
            kept, dropped, flags = await research.verify_sources(raw, since, now, self._fetch)
            fresh = [k for k in kept if k.published_at is not None and k.published_at >= since]
            sources = [{"url": k.url, "publisher": k.publisher,
                        "published_at": k.published_at.isoformat() if k.published_at else None,
                        "quote": k.quote, "verified": k.verified} for k in fresh]
            step_data = {"kind": "why", "dropped": dropped, "flags": flags,
                         "sources": len(sources)}
            if research._truthy(data.get("nothing_found")) or not fresh:
                return WhyResult(None, self._step("verdict", False, "no reason found",
                                                  data=step_data, cost=cost,
                                                  latency=self._mono() - t0), sources)
            # a rating the answer did not give becomes 0.0 below; say so, or it reads as
            # a reason judged weak (spec §18.31)
            step_data = {**step_data,
                         "rated": _number(data.get("sentiment")) is not None
                         and _number(data.get("materiality")) is not None}
            payload = {"relevant": True, "is_new": True,
                       "direction": data.get("direction") or "none",
                       "sentiment": data.get("sentiment")
                       if _number(data.get("sentiment")) is not None else 0.0,
                       "materiality": data.get("materiality")
                       if _number(data.get("materiality")) is not None else 0.0,
                       "gist": data.get("gist") or "", "event_type": data.get("event_type"),
                       "confidence": data.get("confidence"),
                       "published_guess": sources[0]["published_at"]}
            v = parse_verdict(payload, model=str(getattr(self.gemini, "model", "")),
                              tier="gemini")
            if v is None:
                return WhyResult(None, self._step("verdict", False, "bad llm output",
                                                  data=step_data, cost=cost,
                                                  latency=self._mono() - t0), sources)
            return WhyResult(v, self._step("verdict", True, f"why: {v.gist}", data=step_data,
                                           cost=cost, latency=self._mono() - t0), sources)
        except Exception as e:                                    # noqa: BLE001
            self.errors += 1
            log.warning("listen why failed: %s", type(e).__name__)
            return WhyResult(None, self._step("verdict", False, f"error: {type(e).__name__}",
                                              data={"kind": "why"},
                                              latency=self._mono() - t0))

    # -------------------------------------------------------------- health

    def state(self) -> tuple[str, str]:
        """(state, detail) for the page's LLM pill:
        up        answering as designed: the cheap Gemini model for the one read and
                  the desk (2026-12-24). Without it: free models for desk / judge,
                  Gemini direct for the verdict (2026-12-22)
        fallback  the cheap read failed so the bigger model (or OpenRouter paid)
                  answered. Without it: free tier busy / out of quota so Gemini answers
                  desk / judge, or Gemini failed so OpenRouter paid answered the verdict
        capped    today's listen spend reached the daily cap, or the budget already
                  refused a headline read / final check today (they stop before the
                  cap is spent — ``budget_refusal``): billed calls refused
        down      no backend configured, or nothing has answered today"""
        now = self._clock()
        spent, cap = self.ledger.spent(now), self._cap()
        if not self.openrouter.has_key and self.gemini is None:
            return "down", "no LLM key configured"
        if cap > 0 and spent >= cap - 1e-6:
            return "capped", f"daily cap reached (${spent:.2f} / ${cap:.2f}); free tier only"
        r = self.budget_refusal(now)
        if r is not None:
            what = ("headline reads and news searches" if r["priority"] == "breaking"
                    else "headline reads")
            return "capped", (f"today's budget refuses {what} (first refused at "
                              f"${r['spent']:.2f} / ${cap:.2f})")
        recent = 3600.0
        t = self._mono()
        refused = self._paid_refused_at is not None and t - self._paid_refused_at < recent
        if self._fast() is not None:
            # the free tier is not asked for the read or the desk: its state is not
            # the pill's business
            if self.last_fallback:
                who = "OpenRouter paid" if self.last_ok == "paid" else "the bigger model"
                return "fallback", (f"the read model did not answer — {who} did "
                                    "(billed, under the cap)")
        elif self.gemini is not None and (not self.openrouter.has_key or self.free_busy()
                                          or self.last_fallback):
            why = ("no OpenRouter key" if not self.openrouter.has_key else
                   f"free models not answering ({self.last_free_error or 'no answer'})"
                   if t < self._free_down_until else
                   "free tier busy / out of today's quota" if self.free_busy() else
                   "OpenRouter paid answered the verdict (Gemini failed)"
                   if self.last_ok == "paid" else
                   "free tier missed — Gemini answered the desk / judge")
            return "fallback", f"{why} (billed, under the cap)"
        if self.last_ok is None and self.calls_today and self.errors:
            return "down", "no LLM call has succeeded today"
        if refused and self.gemini is None:
            return "fallback", "OpenRouter paid tier refused (no credits)"
        return "up", f"answering as designed (last: {self.last_ok or 'none yet'})"

    def health(self) -> dict:
        now = self._clock()
        busy = max(0.0, self._free_busy_until - self._mono())
        state, detail = self.state()
        spent, cap = round(self.ledger.spent(now), 4), self._cap()
        calls = self.calls_today if self._calls_day == to_et(now).date() else 0
        return {"state": state,
                "detail": f"{detail} · ${spent:.2f} / ${cap:.2f} today · {calls} calls",
                "items_today": calls, "last_ok": self.last_ok,
                "openrouter": self.openrouter.has_key, "gemini": self.gemini is not None,
                "spent_today": round(self.ledger.spent(now), 4), "cap": self._cap(),
                "free_busy_until": (datetime.fromtimestamp(now.timestamp() + busy,
                                                           tz=timezone.utc).isoformat()
                                    if busy > 0 else None),
                "calls_today": self.calls_today if self._calls_day == to_et(now).date() else 0,
                "free_down": self.free_down, "last_free_error": self.last_free_error,
                "gemini_paused": self.gemini_paused,
                "errors": self.errors}


def build_llm(app_settings: Any, settings: Callable[[], ListenSettings], *,
              record: Optional[Record] = None) -> TieredLLM:
    """The live TieredLLM from app settings (keys read here, never logged)."""
    try:
        gemini = research.make_backend("gemini", app_settings)
    except research.BackendError:
        gemini = None
    return TieredLLM(settings=settings,
                     openrouter_key=str(getattr(app_settings, "openrouter_api_key", "") or ""),
                     gemini=gemini, record=record)
