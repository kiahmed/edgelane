"""The two public places where Bitcoin's developers write (spec FL-3): the Delving
Bitcoin forum and the bitcoin-dev mailing list. No account, no key.

Not every post is read. A shortlist made WITHOUT a model picks the threads (owner,
2026-12-30: "do not read every post"):

forum          the title names a thread that is already big, by an author with standing;
               or it is being read fast; or its first post is liked. Never: an author
               with no standing and no likes, and the Meta and Philosophy sections.
mailing list   the subject says it is a proposal; or the same subject is on the forum's
               shortlist; or several answers within the hour.

The numbers are a first guess from one evening (spec FL-3) and are saved with every
item that passes, so they can be judged later. What is read is the first post and what
its own author wrote after it — never the whole thread. A thread is read again only
when its author writes again.
"""
from __future__ import annotations

import hashlib
import html
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional

from app.path_a.listen.btc_price import _when

log = logging.getLogger("edgelane.path_a.listen.btc_forums")

FORUM = "https://delvingbitcoin.org"
LIST_FEED = "https://gnusha.org/pi/bitcoindev/new.atom"
HEADERS = {"User-Agent": "feed-reader/1.0"}
MAX_BYTES = 4_000_000
MAX_TEXT = 6000                      # characters of a thread shown to the model

SKIP_SECTIONS = frozenset({2, 5})    # Meta, Philosophy
BIG_VIEWS, BIG_POSTS = 5000, 75
MIN_STANDING = 2
VIEWS_PER_HOUR, MIN_VIEWS = 100.0, 30
FIRST_LIKES = 10
BIG_PAGES = 4                        # pages of the topic list searched for big threads
BIG_EVERY_S = 6 * 3600.0
BURST_ANSWERS = 3
PROPOSAL = re.compile(r"\[?\bBIP\b.{0,12}\b(?:proposal|draft)\b|\bjoint statement\b|"
                      r"\b(?:draft|proposed) BIP\b", re.I)
REPLY = re.compile(r"^\s*(?:re|aw|fwd?)\s*:\s*", re.I)
LIST_TAG = re.compile(r"\[bitcoin-?dev\]\s*", re.I)
WORD = re.compile(r"[A-Za-z][A-Za-z0-9\-]{4,}")
#: Words that name no thread in particular.
COMMON = frozenset("""
about after against alternative analysis another approach attack attacks based before being
better between bitcoin block blocks blockchain chain client consensus contract contracts core
could covenant covenants cross current data design discussion draft efficient enabling
exploring faster feedback first force forks great hash hashes implementation improving
introducing layer lightning mempool mining model miner miners multi network nodes output
payment payments performance policy pools private privacy proof proofs proposal proposed
protocol public question quantum relay research resistant review script scripts secure security
should signature signatures simple single small soft-fork softfork some spending state support
taproot testing their there these things thoughts through towards transaction transactions
coins cryptographic cryptography delving disabling expectation hardware hash-based joint
mechanism migration needs opt-in post-quantum prioritization prototype quantum-vulnerable
quickly secp256k1 signing stateful stateless statement static backups types upgrade welcome
under update using utxos validation version wallet wallets where which while with without
""".split())

Get = Callable[[str], Awaitable[tuple[int, Optional[bytes]]]]


@dataclass
class Thread:
    """A thread worth one read."""
    place: str                       # "delving" | "bitcoindev"
    key: str                         # its item key: a new one when its author writes again
    title: str
    url: str
    author: str
    published_at: datetime           # when the newest of what is read here was written
    text: str
    why: str                         # why it was picked, in plain words
    numbers: dict = field(default_factory=dict)
    active_at: Optional[datetime] = None            # the newest answer by anyone (mailing list)
    first_at: Optional[datetime] = None             # when the thread itself was started
    first_text: str = ""
    later: list[tuple[int, str, datetime]] = field(default_factory=list)   # (post number, text, when)

    def after(self, post: int) -> str:
        """What its author wrote after post number ``post``."""
        return "\n\n".join(x for n, x, _ in self.later if n > post)[-MAX_TEXT // 2:]

    def before(self, post: int) -> str:
        """Its first post, and what its author added up to post number ``post``."""
        old = "\n\n".join(x for n, x, _ in self.later if n <= post)
        return f"{self.first_text[:2500]}\n\n{old[-1500:]}".strip()

    def old_to(self, since: datetime) -> Optional[int]:
        """The author's last post from before ``since``, when a newer one follows it: an
        old thread is not made new by a fresh word in it. None = all old, or all new."""
        own = ([(1, self.first_at)] if self.first_at else []) + [(n, at) for n, _, at in self.later]
        old = [n for n, at in own if at < since]
        return max(old) if old and len(old) < len(own) else None


def thread_of(key: Any) -> tuple[str, int]:
    """An item key → (its thread, the last post that was read)."""
    root, _, n = str(key or "").partition(":")
    return root, int(n) if n.isdigit() else 1


def plain(cooked: Any) -> str:
    """A post's HTML → its words. Quoted posts and code blocks are left out."""
    s = str(cooked or "")
    s = re.sub(r"(?is)<(aside|script|style|pre)\b.*?</\1>", " ", s)
    s = re.sub(r"(?i)</(p|li|h\d|div|tr|blockquote)>|<br\s*/?>", "\n", s)
    s = html.unescape(re.sub(r"(?s)<[^>]+>", " ", s))
    return "\n".join(x for x in (" ".join(ln.split()) for ln in s.splitlines()) if x)


def subject(title: Any) -> str:
    """A subject without its "Re:" and list tag."""
    t, was = " ".join(str(title or "").split()), None
    while t != was:
        was, t = t, LIST_TAG.sub("", REPLY.sub("", t)).strip()
    return t


def same_subject(a: str, b: str) -> bool:
    def flat(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", re.sub(r"\[[^\]]*\]", " ", s.lower())).strip()
    x, y = flat(a), flat(b)
    return bool(x) and x == y


def _n(v: Any) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else 0


def names_of_big(topics: Iterable[Mapping]) -> dict[str, int]:
    """Telling words in the titles of the big threads → that thread's id. A word that is
    common in this field, or in many titles, names nothing."""
    topics = list(topics)
    seen = Counter(w for t in topics for w in {x.lower() for x in WORD.findall(
        str(t.get("title") or ""))})
    many = max(3, len(topics) // 6)    # (the hottest name of late 2026 was in 1 of 17)
    out: dict[str, int] = {}
    for t in topics:
        if _n(t.get("views")) >= BIG_VIEWS or _n(t.get("posts_count")) >= BIG_POSTS:
            for w in WORD.findall(str(t.get("title") or "")):
                k = w.lower()
                if k not in COMMON and seen[k] <= many and w[0].isupper():
                    out.setdefault(k, _n(t.get("id")))
    return out


def pick_topic(t: Mapping, users: Mapping[int, Mapping], big: Mapping[str, int],
               now: datetime) -> tuple[Optional[str], dict]:
    """→ (why it is worth reading | None, its numbers). No model."""
    made = _when(t.get("created_at"))
    if made is None:
        return None, {}
    op = next((p for p in t.get("posters") or [] if isinstance(p, Mapping)
               and "original poster" in str(p.get("description") or "").lower()), {})
    who = users.get(op.get("user_id")) or {}
    standing = _n(who.get("trust_level"))
    likes = _n(t["op_like_count"] if t.get("op_like_count") is not None else t.get("like_count"))
    views = _n(t.get("views"))
    hours = max(0.25, (now - made).total_seconds() / 3600)
    nums = {"author": str(who.get("username") or ""), "standing": standing, "views": views,
            "views_per_hour": round(views / hours, 1), "first_post_likes": likes,
            "posts": _n(t.get("posts_count")), "age_h": round(hours, 2)}
    if t.get("category_id") in SKIP_SECTIONS or (standing == 0 and likes == 0):
        return None, nums
    named = next((w for w in WORD.findall(str(t.get("title") or ""))
                  if w.lower() in big and big[w.lower()] != t.get("id")), None)
    if named and standing >= MIN_STANDING:
        return f'about "{named}", already one of the big threads', nums
    if views >= MIN_VIEWS and views / hours >= VIEWS_PER_HOUR:
        return f"read fast: {views / hours:.0f} views an hour", nums
    if likes >= FIRST_LIKES:
        return f"{likes} likes on its first post", nums
    return None, nums


def topic_thread(t: Mapping, data: Any, why: str, nums: dict) -> Optional[Thread]:
    """The first post and its author's own later ones → what is read."""
    posts = ((data or {}).get("post_stream") or {}).get("posts") if isinstance(data, Mapping) else None
    posts = sorted((p for p in posts or [] if isinstance(p, Mapping)
                    and _when(p.get("created_at"))), key=lambda p: _n(p.get("post_number")))
    if not posts:
        return None
    author = str(posts[0].get("username") or "")
    own = [p for p in posts if p.get("username") == author]
    last = own[-1]
    first_text = plain(own[0].get("cooked"))
    numbered = [(_n(p.get("post_number")), plain(p.get("cooked")), _when(p.get("created_at")))
                for p in own[1:]]
    later = [x for _, x, _ in numbered]
    text = first_text
    if later:                              # what is new matters most: it always fits
        tail = "\n\n".join(later)[-MAX_TEXT // 2:]
        text = (f"{first_text[:MAX_TEXT - len(tail) - 40]}\n\n"
                f"[the author, later in the thread]\n{tail}")
    tid = _n(t.get("id"))
    n = _n(last.get("post_number"))
    return Thread(place="delving", key=f"{tid}" if len(own) == 1 else f"{tid}:{n}",
                  title=str(t.get("title") or "")[:300], url=f"{FORUM}/t/{tid}",
                  author=author, published_at=_when(last.get("created_at")) or datetime.now(timezone.utc),
                  text=text[:MAX_TEXT], why=why, numbers=nums,
                  first_at=_when(own[0].get("created_at")), first_text=first_text,
                  later=numbered)


def parse_feed(raw: bytes) -> Optional[list[dict]]:
    """The mailing list's Atom feed → [{title, author, at, url, text}]. The writers'
    e-mail addresses are not kept. None = not a feed."""
    from defusedxml import ElementTree as SafeET
    ns = "{http://www.w3.org/2005/Atom}"
    try:
        root = SafeET.fromstring(raw)
    except Exception:                                             # noqa: BLE001
        return None
    if not root.tag.endswith("feed"):
        return None
    out = []
    for e in root.findall(f"{ns}entry"):
        at = _when(e.findtext(f"{ns}updated") or e.findtext(f"{ns}published") or "")
        link = e.find(f"{ns}link")
        url = str(link.get("href") or "") if link is not None else ""
        title = " ".join((e.findtext(f"{ns}title") or "").split())
        body = e.find(f"{ns}content")
        text = "\n".join("".join(body.itertext()).splitlines()) if body is not None else ""
        if at and title and url.startswith("https://"):
            lines = [ln.rstrip() for ln in text.splitlines() if not ln.lstrip().startswith(">")]
            name = (e.findtext(f"{ns}author/{ns}name") or "").split("<")[0]
            out.append({"title": title, "at": at, "url": url,
                        "author": "" if "@" in name else " ".join(name.split())[:80],
                        "text": re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()})
    return out


def pick_mail(rows: list[dict], on_forum: Iterable[str], now: datetime) -> list[Thread]:
    """One thread per subject worth reading. No model."""
    on_forum = list(on_forum)
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(subject(r["title"]).lower(), []).append(r)
    out = []
    for key, group in by.items():
        group.sort(key=lambda r: r["at"])
        starts = [r for r in group if not REPLY.match(LIST_TAG.sub("", r["title"]))]
        first = starts[0] if starts else group[0]
        fresh = [r for r in group if r is not first and r["at"] >= now - timedelta(hours=1)]
        title = subject(first["title"])
        if starts and PROPOSAL.search(title):
            why = "a proposal"
        elif starts and any(same_subject(title, t) for t in on_forum):
            why = "also picked on the forum"
        elif len(fresh) >= BURST_ANSWERS:
            why = f"{len(fresh)} answers within the hour"
        else:
            continue
        if not first["text"]:
            continue
        out.append(Thread(place="bitcoindev", key=hashlib.sha1(key.encode()).hexdigest()[:20],
                          title=title[:300], url=first["url"], author=first["author"],
                          published_at=first["at"], text=first["text"][:MAX_TEXT], why=why,
                          active_at=group[-1]["at"],
                          numbers={"messages_seen": len(group), "answers_last_hour": len(fresh)}))
    return out


class HttpBytes:
    """GET → (status, at most MAX_BYTES). Never raises (→ 599)."""

    def __init__(self, timeout_s: float = 20.0):
        self._timeout, self._client = timeout_s, None

    async def __call__(self, url: str) -> tuple[int, Optional[bytes]]:
        import httpx
        try:
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=self._timeout, headers=HEADERS,
                                                 follow_redirects=True)
            async with self._client.stream("GET", url) as r:
                got = bytearray()
                async for chunk in r.aiter_bytes():
                    got += chunk
                    if len(got) > MAX_BYTES:
                        return 599, None
                return r.status_code, bytes(got)
        except Exception as e:                                    # noqa: BLE001
            log.info("btc forums: request failed: %s", type(e).__name__)
            return 599, None


class Forums:
    """Reads both places; ``check`` → the threads that are on the shortlist now."""

    def __init__(self, *, get: Optional[Get] = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 monotonic: Optional[Callable[[], float]] = None):
        import time
        self._get, self._clock = get or HttpBytes(), clock
        self._mono = monotonic or time.monotonic
        self.big: dict[str, int] = {}
        self._big_at: Optional[float] = None
        self._got: dict[int, tuple[Any, Thread]] = {}     # topic → (its last post, what was read)
        self.faults: dict[str, str] = {}
        self.ok_at: dict[str, datetime] = {}
        self.counts: dict[str, int] = {}

    async def _json(self, url: str) -> tuple[int, Any]:
        import json
        st, raw = await self._get(url)
        if st != 200 or raw is None:
            return st, None
        try:
            return 200, json.loads(raw)
        except ValueError:
            return 598, None

    def _fault(self, place: str, status: int) -> None:
        self.faults[place] = ("It could not be reached." if status >= 599 else
                              "Its answer could not be read." if status in (200, 598) else
                              f"It answered HTTP {status}.")

    async def _load_big(self, first: list) -> None:
        topics = list(first)
        for page in range(1, BIG_PAGES):
            st, d = await self._json(f"{FORUM}/latest.json?no_definitions=true&page={page}")
            rows = ((d or {}).get("topic_list") or {}).get("topics") if isinstance(d, Mapping) else None
            if st != 200 or not isinstance(rows, list):
                return                       # keep the names we have; tried at the next check
            topics += rows
        self.big = names_of_big(t for t in topics if isinstance(t, Mapping))
        self._big_at = self._mono()

    async def forum(self, max_age_h: float) -> list[Thread]:
        st, d = await self._json(f"{FORUM}/latest.json")
        rows = ((d or {}).get("topic_list") or {}).get("topics") if isinstance(d, Mapping) else None
        if st != 200 or not isinstance(rows, list):
            self._fault("delving", st)
            return []
        rows = [t for t in rows if isinstance(t, Mapping)]
        if self._big_at is None or self._mono() - self._big_at >= BIG_EVERY_S:
            await self._load_big(rows)
        users = {u.get("id"): u for u in (d.get("users") or []) if isinstance(u, Mapping)}
        now = self._clock()
        since = now - timedelta(hours=max_age_h)
        out: list[Thread] = []
        failed = 0
        for t in rows:
            made = _when(t.get("created_at"))
            if made is None or made < since:
                continue
            why, nums = pick_topic(t, users, self.big, now)
            if why is None:
                continue
            tid, mark = _n(t.get("id")), t.get("last_posted_at")
            held = self._got.get(tid)
            if held is None or held[0] != mark:            # new, or something was added to it
                st, data = await self._json(f"{FORUM}/t/{tid}.json")
                th = topic_thread(t, data, why, nums) if st == 200 else None
                if th is None:
                    failed = failed or st
                    continue
                held = self._got[tid] = (mark, th)
            out.append(held[1])
        self._got = {k: v for k, v in self._got.items() if v[1] in out}
        self.counts["delving"] = len(rows)
        if failed:
            self._fault("delving", failed)
        elif self._big_at is None:
            self.faults["delving"] = ("Its list of big threads could not be read, so new threads "
                                      "about them are not picked for that reason.")
            self.ok_at["delving"] = now
        else:
            self.faults.pop("delving", None)
            self.ok_at["delving"] = now
        return out

    async def mail(self, max_age_h: float, on_forum: Iterable[str]) -> list[Thread]:
        st, raw = await self._get(LIST_FEED)
        rows = parse_feed(raw) if st == 200 and raw else None
        if rows is None:
            self._fault("bitcoindev", st)
            return []
        now = self._clock()
        self.faults.pop("bitcoindev", None)
        self.ok_at["bitcoindev"] = now
        self.counts["bitcoindev"] = len(rows)
        since = now - timedelta(hours=max_age_h)
        return [t for t in pick_mail(rows, on_forum, now)
                if (t.active_at or t.published_at) >= since]

    async def check(self, max_age_h: float) -> list[Thread]:
        got = await self.forum(max_age_h)
        return got + await self.mail(max_age_h, [t.title for t in got])
