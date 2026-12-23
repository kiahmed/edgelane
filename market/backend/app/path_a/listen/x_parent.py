"""Parent post on demand (owner, 2026-12-22; spec §18.18).

A followed account often answers with almost nothing — "Yes", "True", "Exactly" —
and the meaning is in the post it answers. Every stream line already carries that
post's id for free; reading its text costs one X post read. So the parent is read
only when it is needed, and as cheaply as possible:

1. **Is it needed?** (code, free) The post is a reply or a quote, its own text —
   without @mentions, links and emoji — has at least ``MIN_LETTERS`` letters (an
   emoji-only reply stays out, as before) and is shorter than
   ``desk.parent_below_chars``, it carries no $CASHTAG, and it is not a plain
   non-assertion ("lol", "ok", "thanks"). Longer posts are read on their own, as before.
2. **Memory first.** (free) A parent one of our own listeners heard (a followed
   account answering another followed account) is taken from memory.
3. **Otherwise one post read**, cached per parent id (ten replies under one post
   cost one read; a parent that is really gone is not re-read, a read X did not
   answer is tried again after 5 minutes and counts toward no limit here — but three
   such failures in a row pause every read for 5 minutes), under ``desk.parent_daily`` per ET day and
   ``desk.parent_per_author_daily`` per author, and inside the X daily cap.
4. **Is the parent business?** (code, free) It needs a $CASHTAG, a business keyword
   or ``desk.min_text_chars`` of text. If not, the reply is left as it was and the
   usual substance filter drops it — no LLM call.

A parent that passes is attached as ``meta["parent"] = {"author", "text", "kind"}``;
the substance filter then keeps the post and every prompt shows the pair
("this post replies to @x: …"). Nothing here calls an LLM. Never raises.
"""
from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

from app.path_a.listen.desk import CASHTAG, clean_text, has_keyword
from app.path_a.listen.models import MAX_HEADLINE, RawItem

log = logging.getLogger("edgelane.path_a.listen.x_parent")

ET = ZoneInfo("America/New_York")
MIN_LETTERS = 2                  # "No" counts; "💯", "!!" and a bare link don't
MEMORY_MAX = 3000                # posts we heard, by id (author, text)
CACHE_MAX = 1000                 # parents read (or found gone), by id
PARENT_TEXT_MAX = 600
FAILS_BEFORE_PAUSE = 3           # reads X did not answer, in a row → pause every read
PAUSE_S = 300.0
RETRY_AFTER_S = 300.0            # a read X did not answer: that parent is tried again after this
#: Replies that assert nothing, whatever they answer (review batch 12, LOW 4).
NON_ASSERTIONS = frozenset({"lol", "lmao", "haha", "hah", "ok", "okay", "wow", "thanks",
                            "thank you", "thx", "cool", "nice", "congrats",
                            "congratulations"})
HEADLINE_PARENT_CHARS = 200

Lookup = Callable[[str], Awaitable[Optional[dict]]]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def post_id(item: RawItem) -> Optional[str]:
    k = str(item.item_key or "")
    return k[2:] if k.startswith("x-") else None


def is_business(text: str, min_chars: int) -> bool:
    """A parent worth an LLM's time: a $CASHTAG, a business word, or real length."""
    clean = clean_text(text or "")
    return bool(CASHTAG.search(text or "")) or has_keyword(clean) or len(clean) >= min_chars


class ParentContext:
    def __init__(self, lookup: Optional[Lookup], settings: Callable[[], Any], *,
                 clock: Callable[[], datetime] = _utcnow):
        self._lookup = lookup
        self._settings = settings
        self._clock = clock
        self._heard: OrderedDict[str, tuple[Optional[str], str]] = OrderedDict()
        self._cache: OrderedDict[str, Optional[dict]] = OrderedDict()
        self._day: Optional[date] = None
        self._by_author: dict[str, int] = {}
        self.reads = 0                    # billed X reads today
        self.from_memory = 0
        self.attached = 0
        self.refused = 0                  # needed, but a cap said no
        self.not_business = 0
        self.failed = 0                   # reads X did not answer (retried later)
        self._retry_at: dict[str, datetime] = {}
        self._fails_in_row = 0
        self._paused_until: Optional[datetime] = None
        self.pauses = 0
        self.last_note: Optional[str] = None

    # ---- state
    def _roll(self) -> None:
        d = self._clock().astimezone(ET).date()
        if d != self._day:
            self._day, self._by_author = d, {}
            self.reads = self.from_memory = self.attached = 0
            self.refused = self.not_business = self.failed = 0

    def health(self) -> dict:
        self._roll()
        d = self._desk()
        return {"reads_today": self.reads, "daily_cap": getattr(d, "parent_daily", 0),
                "from_memory": self.from_memory, "attached": self.attached,
                "refused": self.refused, "not_business": self.not_business,
                "failed": self.failed, "pauses": self.pauses,
                "paused": bool(self._paused_until and self._clock() < self._paused_until),
                "note": self.last_note}

    def _desk(self) -> Any:
        try:
            return self._settings().desk
        except Exception:                                         # noqa: BLE001
            return None

    def remember(self, item: RawItem) -> None:
        """Keep a heard post so a later reply to it costs nothing."""
        pid = post_id(item)
        if not pid:
            return
        self._heard[pid] = (item.author, (item.text or item.headline or "")[:PARENT_TEXT_MAX])
        self._heard.move_to_end(pid)
        while len(self._heard) > MEMORY_MAX:
            self._heard.popitem(last=False)

    # ---- the decision
    def needs(self, item: RawItem) -> bool:
        d = self._desk()
        meta = item.meta or {}
        if d is None or item.platform != "x" or not meta.get("parent_id") \
                or meta.get("parent") or int(getattr(d, "parent_below_chars", 0) or 0) <= 0:
            return False
        raw = item.text or item.headline or ""
        if CASHTAG.search(raw):
            return False
        clean = clean_text(raw)
        if clean.lower().strip(" .!?,") in NON_ASSERTIONS:
            return False
        letters = sum(1 for ch in clean if ch.isalpha())
        return MIN_LETTERS <= letters and len(clean) < int(d.parent_below_chars)

    async def _read(self, pid: str, author: str) -> Optional[dict]:
        if pid in self._heard:
            a, t = self._heard[pid]
            self.from_memory += 1
            return {"author": a, "text": t}
        if pid in self._cache:
            return self._cache[pid]
        d = self._desk()
        if self._lookup is None or self.reads >= int(getattr(d, "parent_daily", 0) or 0) \
                or self._by_author.get(author, 0) >= int(getattr(d, "parent_per_author_daily", 0) or 0):
            self.refused += 1
            self.last_note = "parent not read (daily limit)"
            return None
        now = self._clock()
        if self._retry_at.get(pid, now) > now:
            return None                           # it failed a moment ago: not yet
        if self._paused_until is not None and now < self._paused_until:
            return None                           # X is not answering: no reads for now
        got = await self._lookup(pid)
        if got is None:
            # FAILS_BEFORE_PAUSE in a row → no reads at all for PAUSE_S: a dead lookup
            # endpoint must not hold the stream 4 s per reply or drain the X daily cap
            # (review batch 12 re-check, LOW)
            self._fails_in_row += 1
            if self._fails_in_row >= FAILS_BEFORE_PAUSE:
                self._paused_until = now + timedelta(seconds=PAUSE_S)
                self._fails_in_row = 0
                self.pauses += 1
            # not read this time (cap, usage unknown, timeout, error): nothing counted
            # here, nothing remembered as gone — a later reply may try again
            self.failed += 1
            self.last_note = "parent not read (X did not answer)"
            self._retry_at[pid] = now + timedelta(seconds=RETRY_AFTER_S)
            while len(self._retry_at) > CACHE_MAX:
                self._retry_at.pop(next(iter(self._retry_at)))
            return None
        self._retry_at.pop(pid, None)
        self._fails_in_row = 0
        self.reads += 1
        self._by_author[author] = self._by_author.get(author, 0) + 1
        out = ({"author": got.get("author"), "text": str(got.get("text") or "")[:PARENT_TEXT_MAX]}
               if isinstance(got, dict) and got.get("text") else None)
        self._cache[pid] = out                    # read, or really gone: never re-read
        while len(self._cache) > CACHE_MAX:
            self._cache.popitem(last=False)
        return out

    async def enrich(self, item: RawItem) -> RawItem:
        """``item``, with ``meta["parent"]`` when a thin reply's parent is business.
        Always remembers the post. Never raises."""
        try:
            self._roll()
            self.remember(item)
            if not self.needs(item):
                return item
            meta = dict(item.meta or {})
            par = await self._read(str(meta["parent_id"]), str(item.author or "?"))
            if par is None:
                return item
            d = self._desk()
            if not is_business(par["text"], int(getattr(d, "min_text_chars", 40) or 40)):
                self.not_business += 1
                return item
            meta["parent"] = {"author": par.get("author"), "text": par["text"],
                              "kind": meta.get("parent_kind") or "reply"}
            self.attached += 1
            # the pair in one line: the story's repeat check and the flow page then see
            # 'Yes — replying to @x: …', not ten identical "Yes"
            verb = "quoting" if meta["parent"]["kind"] == "quote" else "replying to"
            head = (f"{item.headline} — {verb} @{par.get('author') or 'unknown'}: "
                    f"{par['text'][:HEADLINE_PARENT_CHARS]}")[:MAX_HEADLINE]
            return replace(item, meta=meta, headline=head)
        except Exception as e:                                    # noqa: BLE001
            self.last_note = f"parent read failed ({type(e).__name__})"
            log.warning("x parent: %s", self.last_note)
            return item
