"""The market desk — key people and institutions, whatever the ticker (spec §18.11).

Global accounts (pa_sources rows with ticker ``*``) ride the same X stream as the
per-ticker handles. A post from one of them comes here and goes through:

1. **filter (code).** Is the post substantial enough to spend a triage call on?
   The free tier is limited (50 calls/day until credits are bought), so:
   - after removing @mentions, URLs and emoji, shorter than ``min_text_chars`` with
     no $CASHTAG and no business keyword → dropped;
   - a reply to a non-global account shorter than ``min_reply_chars`` → dropped;
   - per-author and total daily triage caps.
2. **judge (triage, free tier; Gemini if no OpenRouter key / free tier busy).**
   Which US tickers, sectors or the whole market does it affect, which way, and how
   much? Validated in code: ticker format, ≤ ``max_tickers_per_post``, clamped numbers.
3. **decision.** Tickers with confidence ≥ ``min_ticker_confidence`` (and the post at
   least ``min_materiality``):
   - a ticker with an analyst (watched, or already on demand today) gets a derived
     item (same post, ``symbols=(ticker,)``, ``meta.desk``) — it then runs through
     that analyst's normal flow (judge → verdict → stock → options → decision);
   - any other ticker is first checked to exist (one batched Tradier quote, so a
     hallucinated symbol is dropped), then gets an **on-demand analyst** for the rest
     of the ET day (≤ ``max_new_per_post`` per post, ≤ ``max_on_demand_daily``/day,
     inside the service's ticker budget);
   - market-wide or sector news at ≥ ``publish_min_materiality`` is published once to
     the market-movers topic (publish.py; off by default).

Every desk item is recorded as a FlowItem under ticker ``*`` so the flow page shows
it. Listen only: nothing here places, books or sizes a trade.
"""
from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.listen import prompts
from app.path_a.listen.etfs import INDEX_SYMBOLS, etfs_for
from app.path_a.listen.llm import CURRENT_ITEM
from app.path_a.listen.models import DESK, FlowItem, RawItem, Step, flow_id, item_row
from app.path_a.listen.publish import build_message
from app.path_a.listen.settings import DeskSettings, ListenSettings

log = logging.getLogger("edgelane.path_a.listen.desk")
ET = ZoneInfo("America/New_York")

TICKER_RE = re.compile(r"^[A-Z]{1,5}(?:[.\-][A-Z]{1,2})?$")
#: Cash / volatility indexes and private companies are never tickers; ETFs are allowed
#: (a sector or the whole market maps to them — ``etfs.etfs_for``).
MAX_ETFS_PER_POST = 3
NOT_TICKERS = INDEX_SYMBOLS | frozenset({"SPACEX", "XAI", "OPENAI"})
CASHTAG = re.compile(r"\$[A-Za-z]{1,5}\b")
URL = re.compile(r"https?://\S+")
MENTION = re.compile(r"@[A-Za-z0-9_]{1,15}")
LEADING_MENTIONS = re.compile(r"^(?:\s*@[A-Za-z0-9_]{1,15})+")
DIRECTIONS = ("up", "down", "none")
KEEP_ITEMS = 200
QUEUE_MAX = 500

#: Business words that keep a short post (lower case, whole words).
KEYWORDS = frozenset("""
tariff tariffs fed rate rates hike cut inflation cpi jobs payrolls gdp recession economy
earnings revenue guidance profit deal merger acquisition acquire acquires buyout ipo stock
stocks shares market markets ban bans sanction sanctions export exports import imports chip
chips semiconductor semiconductors ai gpu nvidia tesla apple microsoft google amazon meta
oil gas energy opec crypto bitcoin contract contracts order orders regulation regulator
approve approved approval fda sec ftc antitrust lawsuit probe investigation tax taxes
budget debt treasury bond bonds yields dollar china defense pentagon nasa starship starlink
robotaxi optimus production factory delivery deliveries layoffs strike recall
""".split())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def et_day(t: datetime) -> date:
    return t.astimezone(ET).date()


def _clamp(v: Any, lo: float, hi: float, default: float = 0.0) -> float:
    if isinstance(v, bool):
        return default
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x:
        return default
    return min(max(x, lo), hi)


def _dir(v: Any) -> str:
    v = str(v or "").strip().lower()
    return v if v in DIRECTIONS else "none"


def _words(s: Any, n: int) -> str:
    w = " ".join(str(s or "").split()).split(" ")
    return " ".join(w[:n]).strip()


# ------------------------------------------------------------------ filter --

def reply_key(item: RawItem) -> Optional[str]:
    """The repeat key of a reply / quote read with its parent (x_parent.py): the
    author, the post answered, and the author's OWN words — never the parent's text,
    which would make "No, that is false" a repeat of "Yes" under the same post, and a
    "Yes" a repeat of the post it confirms (review batch 12, MED). None otherwise."""
    meta = item.meta or {}
    if not isinstance(meta.get("parent"), dict) or not meta.get("parent_id"):
        return None
    own = clean_text(item.text or "").lower()
    return f"{str(item.author or '').lower()}|{meta['parent_id']}|{own}"


def own_words(item: RawItem) -> str:
    """What the author wrote (a reply's headline also carries the post it answers)."""
    if isinstance((item.meta or {}).get("parent"), dict):
        return (item.text or item.headline or "")[:400]
    return item.headline


def clean_text(text: str) -> str:
    """The post without URLs, @mentions and emoji/symbols, whitespace collapsed."""
    t = URL.sub(" ", text or "")
    t = MENTION.sub(" ", t)
    t = "".join(ch for ch in t
                if unicodedata.category(ch)[0] not in ("S", "C") or ch in "$%")
    return " ".join(t.split())


def has_keyword(text: str) -> bool:
    words = re.findall(r"[a-z]+", (text or "").lower())
    return any(w in KEYWORDS for w in words)


def prefilter(item: RawItem, global_handles: Iterable[str], d: DeskSettings,
              hot: bool = False) -> tuple[bool, str]:
    """→ (keep, reason). Pure. ``hot``: the author made a material post in the last
    ``hot_window_min`` — in a burst ("Kill Bill", "Such ingratitude" on 2025-06-05)
    short posts and short replies carry the story, so both floors drop to
    ``hot_text_chars`` (emoji / "💯" / one word stay out)."""
    if isinstance((item.meta or {}).get("parent"), dict):
        # a thin reply whose parent was read and found to be business (x_parent.py)
        return True, "reply read with the post it answers"
    raw = item.text or item.headline or ""
    clean = clean_text(raw)
    tagged = bool(CASHTAG.search(raw)) or has_keyword(clean)
    min_text = min(d.min_text_chars, d.hot_text_chars) if hot else d.min_text_chars
    min_reply = min(d.min_reply_chars, d.hot_text_chars) if hot else d.min_reply_chars
    if len(clean) < min_text and not tagged:
        return False, f"too short ({len(clean)} chars, no cashtag/keyword)"
    is_reply = bool((item.meta or {}).get("is_reply"))
    m = LEADING_MENTIONS.match(raw)
    if is_reply or m:
        g = {h.lower() for h in global_handles}
        lead = [h[1:].lower() for h in MENTION.findall(m.group(0))] if m else []
        to_global = any(h in g for h in lead)
        if not to_global and len(clean) < min_reply and not CASHTAG.search(raw):
            return False, f"reply to a non-global account ({len(clean)} chars)"
    return True, "substantial post" + (" (cashtag/keyword)" if tagged else "") + (
        " (author in a burst)" if hot and len(clean) < d.min_text_chars else "")


# ------------------------------------------------------------------ triage --

@dataclass
class TickerCall:
    ticker: str
    direction: str
    confidence: float
    why: str
    derived: bool = False          # an ETF the code mapped from a sector (not the model's)


@dataclass
class Triage:
    relevant: bool
    market_wide: bool
    market_direction: str
    materiality: float
    gist: str
    sectors: list[dict] = field(default_factory=list)
    tickers: list[TickerCall] = field(default_factory=list)
    model: str = ""
    tier: str = "free"
    repeat: bool = False           # the model: adds nothing beyond an earlier post today


def parse_triage(raw: Any, *, max_tickers: int = 6) -> Optional[Triage]:
    """Validate the model's JSON. None when it isn't a usable object."""
    if not isinstance(raw, dict):
        return None
    rel = raw.get("relevant")
    if not isinstance(rel, bool):
        return None
    sectors: list[dict] = []
    for s in raw.get("sectors") or []:
        if isinstance(s, dict) and str(s.get("name") or "").strip():
            sectors.append({"name": _words(s.get("name"), 5)[:60],
                            "direction": _dir(s.get("direction"))})
    tickers: list[TickerCall] = []
    seen: set[str] = set()
    for t in raw.get("tickers") or []:
        if not isinstance(t, dict):
            continue
        sym = str(t.get("ticker") or "").strip().upper().lstrip("$")
        if not TICKER_RE.match(sym) or sym in NOT_TICKERS or sym in seen:
            continue
        seen.add(sym)
        tickers.append(TickerCall(sym, _dir(t.get("direction")),
                                  _clamp(t.get("confidence"), 0.0, 1.0),
                                  _words(t.get("why"), 12)[:120]))
        if len(tickers) >= max_tickers:
            break
    return Triage(relevant=rel, market_wide=raw.get("market_wide") is True,
                  market_direction=_dir(raw.get("market_direction")),
                  materiality=_clamp(raw.get("materiality"), 0.0, 1.0),
                  gist=_words(raw.get("gist"), 20)[:200], sectors=sectors[:8], tickers=tickers,
                  repeat=raw.get("repeat_of_earlier") is True)


# -------------------------------------------------------------------- desk --

EnsureAnalyst = Callable[[str], Awaitable[tuple[Optional[Any], str]]]
AnalystFor = Callable[[str], Optional[Any]]
VerifySymbols = Callable[[Sequence[str]], Awaitable[Optional[set]]]


@dataclass
class DeskDeps:
    settings: Callable[[], ListenSettings]
    llm: Any                                     # TieredLLM (desk_json)
    store: Any = None                            # ListenStore (save_item)
    analyst_for: AnalystFor = lambda t: None     # existing analyst (watched / on demand)
    ensure_analyst: Optional[EnsureAnalyst] = None   # (ticker) -> (analyst|None, reason)
    verify_symbols: Optional[VerifySymbols] = None   # → existing symbols (None = unknown)
    global_handles: Callable[[], frozenset] = lambda: frozenset()
    publisher: Any = None                        # MarketMoversPublisher
    #: (item, triage) for each post that matters: the Bitcoin listener takes the read as
    #: it is, so nothing is heard or judged twice. Must only enqueue.
    on_read: Optional[Callable[[FlowItem, Triage], None]] = None
    clock: Callable[[], datetime] = _utcnow


class MarketDesk:
    def __init__(self, deps: DeskDeps):
        self.d = deps
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        self._task: Optional[asyncio.Task] = None
        self.items: deque[FlowItem] = deque(maxlen=KEEP_ITEMS)
        self._day: Optional[date] = None
        self._by_author: dict[str, int] = {}
        self.triage_calls = 0
        self.dropped_full = 0
        self.routed = 0
        self.published = 0
        self.errors = 0
        self._seen: set[str] = set()
        # today's material posts: (shingles, item id, at, author, gist) — a repost is
        # never triaged twice nor published twice (E2E sim, 2026-12-22)
        self._material: list[tuple[frozenset, str, datetime, str, str]] = []
        self._replies: dict[str, tuple[str, str]] = {}    # reply_key → (item id, gist)
        self.repeats = 0

    # ------------------------------------------------------------ surface --

    def submit(self, item: RawItem, already: Iterable[str] = ()) -> bool:
        """Enqueue a global account's post. ``already`` = tickers the router has
        already sent it to (their analysts got the original — no derived copy)."""
        try:
            self.queue.put_nowait((item, frozenset(t for t in already if t != DESK)))
            return True
        except asyncio.QueueFull:
            self.dropped_full += 1
            return False

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="pa.listen.desk")
        return self._task

    async def stop(self) -> None:
        t, self._task = self._task, None
        if t is not None:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):           # noqa: BLE001
                pass

    async def run(self) -> None:
        while True:
            item, already = await self.queue.get()
            try:
                await self.process(item, already)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self.errors += 1
                log.warning("desk: item failed: %s", type(e).__name__)

    def tick(self) -> None:
        self._roll(self.d.clock())

    def reset_day(self) -> int:
        """Forget the day (the service's closeout / a new day's first start; only while
        stopped): the queue, today's items, the per-author counts, the seen posts.
        → queued posts dropped."""
        n = 0
        while True:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            n += 1
        self.items.clear()
        self._day = None
        self._roll(self.d.clock())
        self.dropped_full = self.routed = self.published = self.repeats = self.errors = 0
        return n

    # ---------------------------------------------------------- internals --

    def _s(self) -> ListenSettings:
        try:
            return self.d.settings()
        except Exception:                                         # noqa: BLE001
            return ListenSettings()

    def _roll(self, now: datetime) -> None:
        day = et_day(now)
        if day != self._day:
            self._day = day
            self._by_author = {}
            self.triage_calls = 0
            self._seen = set()
            self._material = []
            self._replies = {}

    def _step(self, f: FlowItem, name: str, ok: Optional[bool], reason: str,
              data: Optional[dict] = None, cost: float = 0.0,
              latency: Optional[float] = None) -> Step:
        st = Step(name=name, ok=ok, reason=reason[:300], at=self.d.clock(), data=data or {},
                  cost_usd=round(cost, 6), latency_s=latency)
        f.steps.append(st)
        f.cost_usd += cost
        return st

    async def _save(self, f: FlowItem) -> None:
        if self.d.store is None:
            return
        try:
            await self.d.store.save_item(f)
        except Exception as e:                                    # noqa: BLE001
            log.warning("desk: save failed: %s", type(e).__name__)

    async def _saved(self, fid: str) -> bool:
        """The store already has this item (a restart mid-day) → don't triage again."""
        fn = getattr(self.d.store, "has_item", None) if self.d.store is not None else None
        if fn is None:
            return False
        try:
            return bool(await fn(fid))
        except Exception:                                         # noqa: BLE001
            return False

    # ------------------------------------------------------------ process --

    async def process(self, item: RawItem, already: frozenset = frozenset()) -> FlowItem:
        tok = CURRENT_ITEM.set(flow_id(DESK, item.platform, item.item_key))
        try:
            return await self._process(item, already)
        finally:
            CURRENT_ITEM.reset(tok)

    async def _process(self, item: RawItem, already: frozenset = frozenset()) -> FlowItem:
        now = self.d.clock()
        self._roll(now)
        s = self._s()
        d = s.desk
        f = FlowItem(id=flow_id(DESK, item.platform, item.item_key), ticker=DESK,
                     day=et_day(item.heard_at or now), item=item)
        author = str(item.author or "").lower()

        # 1. filter
        if item.item_key in self._seen or await self._saved(f.id):
            self._step(f, "filter", False, "already triaged today")
            f.outcome = "repeat"
            return f                        # never re-triaged, never overwrites the row
        self.items.append(f)
        if not d.enabled:
            self._step(f, "filter", False, "market desk is off")
            f.outcome = "dropped"
            await self._save(f)
            return f
        keep, why = prefilter(item, self.d.global_handles(), d,
                              hot=self._hot(str(item.author or ""), now, d))
        dup = self._near_duplicate(item) if keep else None
        if dup is not None:
            self._seen.add(item.item_key)
            self._step(f, "filter", False, f"repeat of an earlier post today: {dup[1]}",
                       {"repeat_of": dup[0]})
            f.outcome = "repeat"
            self.repeats += 1
            await self._save(f)
            return f
        if keep and self.triage_calls >= d.total_daily:
            keep, why = False, f"daily triage cap ({d.total_daily}) reached"
        if keep and self._by_author.get(author, 0) >= d.per_author_daily:
            keep, why = False, f"daily cap for @{author} ({d.per_author_daily}) reached"
        self._step(f, "filter", keep, why)
        if not keep:
            f.outcome = "dropped"
            await self._save(f)
            return f
        self._seen.add(item.item_key)
        self._by_author[author] = self._by_author.get(author, 0) + 1
        self.triage_calls += 1

        # 2. judge (triage)
        system, user = prompts.desk_prompt(
            item, now, [(at, a, g) for _sh, _id, at, a, g in self._material])
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        try:
            raw, err, model, tier, cost = await self.d.llm.desk_json(
                DESK, system, user, prompts.DESK_SCHEMA, stage="listen_desk")
        except Exception as e:                                    # noqa: BLE001
            raw, err, model, tier, cost = None, f"error: {type(e).__name__}", "", "free", 0.0
        lat = round(loop.time() - t0, 3)
        tri = parse_triage(raw, max_tickers=d.max_tickers_per_post) if err is None else None
        if tri is None:
            self._step(f, "judge", False, err or "bad llm output",
                       {"model": model, "tier": tier}, cost, lat)
            f.outcome = "error"             # any triage failure (cap, unseeded, bad output…)
            await self._save(f)
            return f
        tri.model, tri.tier = model, tier
        f.direction = tri.market_direction  # type: ignore[assignment]
        tdata = {"model": model, "tier": tier, "relevant": tri.relevant,
                 "repeat_of_earlier": tri.repeat,
                 "market_wide": tri.market_wide, "market_direction": tri.market_direction,
                 "materiality": tri.materiality, "gist": tri.gist, "sectors": tri.sectors,
                 "tickers": [vars(t) for t in tri.tickers],
                 "prompt_version": prompts.PROMPT_VERSION}
        material = tri.relevant and tri.materiality >= s.min_materiality
        reason = (f"m={tri.materiality:.2f} {'market-wide ' if tri.market_wide else ''}{tri.gist}"
                  if tri.relevant else f"not market-moving: {tri.gist}")
        if material and tri.repeat and self._material:
            # the model: nothing new beyond an earlier post today → no routing, no
            # second publish (the analysts would only mark it a repeat anyway)
            self._step(f, "judge", False, f"repeat of an earlier post today: {tri.gist}",
                       tdata, cost, lat)
            f.outcome = "repeat"
            self.repeats += 1
            await self._save(f)
            return f
        self._step(f, "judge", material, reason, tdata, cost, lat)
        if not material:
            f.outcome = "weak"
            await self._save(f)
            return f
        self._remember(item, f.id, tri.gist)
        if self.d.on_read is not None:
            try:
                self.d.on_read(f, tri)
            except Exception as e:                                # noqa: BLE001
                log.warning("desk: on_read failed: %s", type(e).__name__)

        # 3. decision — route tickers, start on-demand analysts, publish
        routed = await self._route(f, item, tri, d, already)
        pub = await self._publish(f, item, tri, d, routed)
        sent = [r for r in routed if r.get("routed")]
        names = ", ".join(r["ticker"] + (" (on demand)" if r.get("on_demand") else "")
                          for r in sent)
        self._step(f, "decision", bool(sent) or bool(pub.get("sent")),
                   (f"→ {names}" if sent else "no ticker routed")
                   + (" · published" if pub.get("sent") else ""),
                   {"tickers": routed, "publish": pub})
        f.outcome = "routed" if (sent or pub.get("sent")) else "weak"
        self.routed += len(sent)
        await self._save(f)
        return f

    def _near_duplicate(self, item: RawItem) -> Optional[tuple[str, str]]:
        """(item id, gist) of an earlier material post today this one repeats
        (normalized-text 3-shingle Jaccard ≥ the analysts' ``DUP_JACCARD``)."""
        from app.path_a.listen.analyst import DUP_JACCARD
        from app.simmer_news import jaccard, normalize_headline, shingles
        rk = reply_key(item)
        if rk is not None:                         # a reply: its own key, exact
            return self._replies.get(rk)
        sh = shingles(normalize_headline(clean_text(item.text or item.headline or "")))
        if not sh:
            return None
        best = max(((jaccard(sh, other), iid, g) for other, iid, _at, _a, g
                    in self._material), default=(0.0, "", ""))
        return (best[1], best[2]) if best[0] >= DUP_JACCARD else None

    def _hot(self, author: str, now: datetime, d: DeskSettings) -> bool:
        """The author made a material post in the last ``hot_window_min`` minutes."""
        if not author or d.hot_window_min <= 0:
            return False
        cut = now - timedelta(minutes=d.hot_window_min)
        return any(a.lower() == author.lower() and at >= cut
                   for _sh, _id, at, a, _g in self._material)

    def _remember(self, item: RawItem, fid: str, gist: str) -> None:
        from app.simmer_news import normalize_headline, shingles
        rk = reply_key(item)
        if rk is not None:
            self._replies[rk] = (fid, gist)
            sh = None                              # never matched by text (see reply_key)
        else:
            sh = shingles(normalize_headline(clean_text(item.text or item.headline or "")))
        self._material.append((frozenset(sh or ()), fid, item.published_at or item.heard_at,
                               str(item.author or ""), gist))

    async def _route(self, f: FlowItem, item: RawItem, tri: Triage, d: DeskSettings,
                     already: frozenset) -> list[dict]:
        calls = [t for t in tri.tickers if t.confidence >= d.min_ticker_confidence]
        # Market-wide / sector news also reaches the sector's ETFs (single names first,
        # so they win the per-post on-demand cap).
        if tri.materiality >= d.min_ticker_confidence:
            have = {t.ticker for t in calls}
            for etf, direction, why in etfs_for(tri.sectors, tri.market_wide,
                                                tri.market_direction, limit=MAX_ETFS_PER_POST):
                if etf not in have:
                    calls.append(TickerCall(etf, direction, tri.materiality, why, derived=True))
        out: list[dict] = []
        unknown = [t.ticker for t in calls
                   if t.ticker not in already and self.d.analyst_for(t.ticker) is None]
        verified: Optional[set] = None
        if unknown and self.d.verify_symbols is not None:
            try:
                verified = await self.d.verify_symbols(unknown)
            except Exception as e:                                # noqa: BLE001
                log.warning("desk: symbol check failed: %s", type(e).__name__)
                verified = None
        new = 0
        for t in calls:
            rec = {"ticker": t.ticker, "direction": t.direction,
                   "confidence": round(t.confidence, 2), "why": t.why,
                   "on_demand": False, "routed": False, "reason": ""}
            if t.derived:
                rec["derived"] = True
            out.append(rec)
            if t.ticker in already:
                rec.update(routed=True, reason="already routed (watched source)")
                continue
            a = self.d.analyst_for(t.ticker)
            if a is None:
                if verified is None:
                    rec["reason"] = "symbol not verified"
                    continue
                if t.ticker not in verified:
                    rec["reason"] = "unknown symbol"
                    continue
                if new >= d.max_new_per_post or self.d.ensure_analyst is None:
                    rec["reason"] = "on-demand cap for this post"
                    continue
                try:
                    a, why = await self.d.ensure_analyst(t.ticker)
                except Exception as e:                            # noqa: BLE001
                    a, why = None, f"error: {type(e).__name__}"
                if a is None:
                    rec["reason"] = why or "no analyst"
                    continue
                new += 1
                rec["on_demand"] = True
            derived = RawItem(platform=item.platform, item_key=item.item_key,
                              headline=item.headline, heard_at=item.heard_at,
                              published_at=item.published_at, url=item.url,
                              author=item.author, symbols=(t.ticker,), text=item.text,
                              meta={**(item.meta or {}), "desk": True, "desk_item": f.id,
                                    "why": t.why, "desk_direction": t.direction})
            try:
                ok = a.submit(derived)
                if asyncio.iscoroutine(ok):
                    ok = await ok
            except Exception as e:                                # noqa: BLE001
                ok = False
                rec["reason"] = f"submit failed: {type(e).__name__}"
            if ok is not False:
                rec.update(routed=True, reason=rec["reason"] or "sent to analyst")
            elif not rec["reason"]:
                rec["reason"] = "analyst queue full"
        return out

    async def _publish(self, f: FlowItem, item: RawItem, tri: Triage, d: DeskSettings,
                       routed: list[dict]) -> dict:
        if not (tri.market_wide or tri.sectors) or tri.materiality < d.publish_min_materiality:
            return {"sent": False, "reason": "not market/sector-level"}
        pub = self.d.publisher
        if pub is None:
            return {"sent": False, "reason": "no publisher"}
        # The model's tickers (with its confidence) vs the ETFs the code derived from a
        # sector / market-wide call — their own field, never dressed up as model
        # confidence (review batch 4, LOW 10).
        tickers = [{k: r[k] for k in ("ticker", "direction", "confidence", "why")}
                   for r in routed if not r.get("derived")] or [
            {"ticker": t.ticker, "direction": t.direction,
             "confidence": round(t.confidence, 2), "why": t.why} for t in tri.tickers]
        etfs = [{"ticker": r["ticker"], "direction": r["direction"], "why": r["why"],
                 "derived": True} for r in routed if r.get("derived")]
        msg = build_message(
            item_id=f.id, at=(item.published_at or item.heard_at).isoformat(),
            author=item.author, url=item.url, headline=own_words(item), gist=tri.gist,
            market_wide=tri.market_wide, market_direction=tri.market_direction,
            materiality=tri.materiality, sectors=tri.sectors, tickers=tickers, etfs=etfs)
        try:
            sent, reason = await pub.publish(msg)
        except Exception as e:                                    # noqa: BLE001
            sent, reason = False, f"error: {type(e).__name__}"
        if sent:
            self.published += 1
        return {"sent": bool(sent), "reason": reason}

    # ----------------------------------------------------------- read API --

    def snapshot(self, limit: int = KEEP_ITEMS) -> dict:
        now = self.d.clock()
        self._roll(now)
        today = et_day(now)
        items = [item_row(f) for f in list(self.items)[-limit:] if f.day == today]
        items.reverse()
        return {"items": items,
                "counts": {"items_today": len(items), "triage_calls_today": self.triage_calls,
                           "routed": self.routed, "published": self.published,
                           "repeats": self.repeats,
                           "dropped_full": self.dropped_full, "errors": self.errors}}
