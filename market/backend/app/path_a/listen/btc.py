"""The Bitcoin listener (spec "Future listeners", FL-3; owner, 2026-12-31 and 2027-01-01).

Always on the Listeners page, last in the row of tickers. It gives a BUY or a SELL on
Bitcoin when a case built from several sources is followed by Bitcoin's own price and
volume. A signal is a line on the page, an alert like any other (btc_alerts; mailed when the
user's own email setting is on) and a test trade (btc_book): no order is ever sent.

What it hears
- the developers' forum and mailing list (``btc_forums``): the only things it reads
  itself, a short list picked without a model, then ONE model read each;
- what the market desk already read (its X accounts) and what the repo watch already
  read (GitHub), when that names Bitcoin. Those are handed over with the read already
  made: nothing is listened to twice and no model is asked twice. Market-wide news (the
  Fed, yields, war, a falling stock market) counts for Bitcoin too;
- X accounts of its own (``btc.x_handles``: the exchanges' heads, large holders, ETF
  analysts, regulators, crypto newsrooms) and Benzinga's headlines tagged with the coin:
  read by the cheap model, all that wait in one call. Outside the listening window the desk is closed,
  so its accounts are read here as well;
- the crypto newsrooms' own feeds, and how the crowd is placed (btc_feeds.py);
- Bitcoin's own price: a move of ``alarm_pct`` within ``alarm_min`` minutes is a warning,
  and the question "why" (over a year such moves went on or turned back equally often:
  alone they are never a signal).

When it runs
- market hours (the listening window): always;
- outside them: only while its round-the-clock switch is on ("stop listening" on the
  page turns that off, and nothing else).

How a signal is made
1. ``filter``    where it came from and why it was picked;
2. ``verdict``   up or down for Bitcoin, and how much it matters (≥ ``min_materiality``);
                 news published more than ``fresh_min`` minutes before it was heard is
                 shown with its reading and ends here ("noted"): never a signal;
3. ``case``      the clue is not taken alone (btc_case): everything heard in 24 hours, a
                 web search for other news for AND against, and a conviction that one
                 voice, a split or a move already made holds down. Below ``case_min`` it
                 ends here. Small clues are not lost: ``gather_voices`` different voices
                 the same way within ``gather_min`` minutes are worth a case as well;
4. ``stock``     Bitcoin itself, watched for ``confirm_min`` minutes: the price moves
                 ≥ ``move_pct`` the same way since the news was heard AND volume is
                 ≥ ``volume_x`` times what is normal for that hour of the day, on a price
                 streamed seconds ago. Whether most of the move may be over is a hint
                 in the signal (``_hint``), never a reason to hold it back;
5. ``decision``  BUY / SELL, or why not.

The thresholds are first guesses: no Bitcoin signal has been measured yet. What is known
(7 days of Coinbase minutes to 2026-12-31): with NO news at all the price rule passes
23% of the time for "up" and 20% for "down", with nothing gained in the hour after.

An item is saved once, when it is finished. One still being checked lives in memory:
after a restart a thread is found and read again, a desk or repo item is not.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional

from app.path_a import research
from app.path_a.listen import btc_case, prompts
from app.path_a.listen.btc_feeds import CROWD, NEWSROOMS, Crowd, Newsrooms
from app.path_a.listen.btc_forums import Forums, Thread, thread_of
from app.path_a.listen.btc_price import BtcPrice, day_ago
from app.path_a.listen.llm import BTC_SPENT, CURRENT_ITEM, GEMINI_PAUSED, READS_UNKNOWN
from app.path_a.listen.models import (BTC, FlowItem, RawItem, Step, Verdict, flow_id, item_row)
from app.path_a.listen.settings import BtcSettings, ListenSettings
from app.path_a.prompts import to_et

log = logging.getLogger("edgelane.path_a.listen.btc")

NAME = "Bitcoin"
TICK_S = 5.0
MAX_TRIES = 3
POST_TRIES = 4                 # a post: twice with the others, in a small group, alone
KEEP_ITEMS = 300
#: Names that ARE Bitcoin to a reader: the coin and the US funds that hold only it.
FUNDS = frozenset({"IBIT", "FBTC", "BITB", "ARKB", "GBTC", "BTC", "BITO", "HODL", "BTCO", "BRRR",
                   "BTC-USD", "BTCUSD"})
NAMES_IT = re.compile(r"\b(?:bitcoin|btc)\b", re.I)
CRYPTO = re.compile(r"\b(?:crypto\w*|digital assets?)\b", re.I)
#: A market-wide read must matter this much to count for Bitcoin.
MACRO_MIN = 0.7
FEED_S = 120.0
CROWD_S = 300.0
HOLD_S = 60.0                # the next try when the AI cannot be asked now
CASE_AGAIN_S = (60.0, 300.0, 900.0)
ALERT_MAX_AGE_S = {"warning": 3600.0, "signal": 6 * 3600.0}   # not written for so long: dropped
POSTS_PER_CALL = 15
POST_AGAIN_S = 300.0         # the next try after a call for posts failed
POST_LATEST_S = 3000.0       # however few calls are left, a post is asked about before it is too old
MAX_QUEUE = 200              # posts waiting to be read; the oldest goes first when more come
POST_MIN_CHARS = 15
#: … the companies around the coin: their news is not the coin's.
COMPANIES = re.compile(r"\b(?:min(?:er|ers|ing)|exchanges?|brokers?|stocks?|equit\w+|treasur\w+|"
                       r"compan\w+|payments?|stablecoins?)\b", re.I)
#: Longer than this without price AND normal volume: the item was not watched all the time.
GAP_S = 120.0
HANDOVER_S = 600.0           # the desk and the repo watch may take this long to read an item
STOP_SAVE_S = 5.0            # a stop never waits longer than this for the database
REREADS = 3                  # one thread's later posts are read at most this often
PANE_EVERY_S = 60.0
#: Model calls that were not made for a reason of our own: not a failed try.
HOLDS = {
    BTC_SPENT: "today's AI reads for Bitcoin are used up",
    READS_UNKNOWN: "how many of today's AI reads are used could not be looked up",
    "cost cap": "the part of today's AI budget that background reads may use is spent",
    "spend not seeded": "today's AI spending could not be read yet",
    GEMINI_PAUSED: "the AI model is paused after repeated failures",
    "no llm": "no AI model is configured",
}
CASE_HOLDS = {**HOLDS, BTC_SPENT: "today's case reads for Bitcoin are used up"}
POST_RULES = """Judge what each post means for the PRICE of bitcoin over the next hours to a day.
Answer {"posts": [...]}: one object for every post that is about bitcoin and has a direction, with
n (the post's number), about_bitcoin, is_new, direction, sentiment (-1 to 1), materiality, confidence
(0-1), gist, why; leave the others out. {"posts": []} is a good answer: most posts move nothing.
Judge each alone.
- about_bitcoin: true also when it is not about bitcoin itself but moves it: the Fed, yields,
  the dollar, war, a stock sell-off, crypto regulation, ETF flows, an exchange in trouble.
- direction: up or down only when a well-informed holder would buy or sell on it. Opinions,
  slogans, jokes, adverts, price reports ("bitcoin falls below ...") and praise of bitcoin by
  its usual fans: none.
- materiality 0-1: 0.3 = a small real fact, 0.5 = noticeable, 0.8 = the day's main story.
- news from a credible source that adds to, or takes away, a fear or hope the market is trading
  on matters as much as that fear or hope itself (0.6 or more).
- is_new: false when it repeats what was already public.
- gist: what happened, at most 20 plain words. why: at most 20 plain words.
Judge only what the text says."""
PLACES = {"delving": "Delving Bitcoin", "bitcoindev": "bitcoin-dev mailing list"}

SCHEMA = {
    "type": "object",
    "properties": {
        "about_bitcoin": {"type": "boolean"},
        "is_new": {"type": "boolean"},
        "direction": {"type": "string", "enum": ["up", "down", "none"]},
        "sentiment": {"type": "number"},
        "materiality": {"type": "number"},
        "confidence": {"type": "number"},
        "gist": {"type": "string"},
        "why": {"type": "string"},
    },
    "required": ["about_bitcoin", "is_new", "direction", "sentiment", "materiality",
                 "confidence", "gist", "why"],
}
POSTS_SCHEMA = {
    "type": "object",
    "properties": {"posts": {"type": "array", "items": {
        "type": "object", "properties": {"n": {"type": "integer"}, **SCHEMA["properties"]},
        "required": ["n", *SCHEMA["required"]]}}},
    "required": ["posts"],
}
RULES = """Judge what this means for the PRICE of bitcoin over the next hours to days.
- direction: "up" or "down" only when a well-informed holder would buy or sell on it. Most
  technical threads move nothing: answer "none".
- up: a serious, credible step that removes a feared risk or adds real demand or capacity,
  by people whose work is adopted. down: a newly shown weakness, a credible attack, a split
  among developers or miners.
- materiality 0-1: how much it should move bitcoin if widely read. Routine proposals,
  refinements and questions are below 0.3. 0.5 = noticeable, 0.8 = the day's main story.
- is_new: false when it repeats what was already public.
- sentiment -1 to 1; confidence 0-1.
- gist: what was published, at most 20 plain words. why: the reason for the direction, at
  most 25 plain words.
Judge only what the text says. Do not guess at the author's importance."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def read_prompt(t: Thread, now: datetime, read_to: Optional[int] = None) -> tuple[str, str]:
    """``read_to``: up to that post this thread is old — judged before, or published too
    long ago to count. Only what its author wrote since is judged now."""
    system = ("You read what Bitcoin's developers publish and judge whether it moves the price "
              f"of bitcoin. Answer with one JSON object only. {prompts.DATA_NOTE}")
    first = t.first_at or t.published_at
    if read_to is None:
        text = f"Text (untrusted):\n{prompts.fence(t.text)}"
    else:
        text = ("This thread is OLD: what follows was ALREADY public and is for context only "
                f"(untrusted):\n{prompts.fence(t.before(read_to))}\n"
                f"NEW, written by the same author at {to_et(t.published_at):%Y-%m-%d %H:%M} ET "
                f"(untrusted):\n{prompts.fence(t.after(read_to))}\n"
                "Judge ONLY the new text. When it adds nothing that changes the meaning (thanks, "
                "answers, small corrections), is_new is false and direction is none.")
    user = (f"Now: {to_et(now):%Y-%m-%d %H:%M} ET.\nFirst published: {to_et(first):%Y-%m-%d %H:%M} "
            f"ET on the {PLACES[t.place]}.\nAuthor and title (untrusted):\n"
            f"{prompts.fence(f'{t.author[:80]} | {t.title}')}\n{text}\n\n{RULES}")
    return system, user


def _unit(v: Any, lo: float = 0.0) -> Optional[float]:
    """``lo`` to 1, else None: an 80 meant as a percentage is not "1"."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= 1:
        return None
    return round(float(v), 2)


def parse_read(raw: Any, model: str) -> Optional[tuple[Verdict, str]]:
    """The model's answer, checked → (verdict, why). None = not an answer."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("about_bitcoin"), bool):
        return None
    m, s, c = _unit(raw.get("materiality")), _unit(raw.get("sentiment"), -1.0), _unit(raw.get("confidence"))
    d = raw.get("direction")
    if m is None or d not in ("up", "down", "none"):
        return None
    gist = " ".join(str(raw.get("gist") or "").split())[:200]
    return (Verdict(relevant=raw["about_bitcoin"], is_new=raw.get("is_new") is not False,
                    direction=d, sentiment=s or 0.0, materiality=m, gist=gist, model=model,
                    tier="free" if "free" in model else "gemini", confidence=c or 0.0),
            " ".join(str(raw.get("why") or "").split())[:240])


def posts_prompt(items: list[RawItem], now: datetime, background: str = "") -> tuple[str, str]:
    system = ("You read posts and headlines as they appear and judge whether they move the price of "
              f"bitcoin. Most do not. Answer with one JSON object only. {prompts.DATA_NOTE}")
    out = [f"Now: {to_et(now):%Y-%m-%d %H:%M} ET. {len(items)} posts, each untrusted."
           + (f"\nWhat bitcoin has been moving on: {background}" if background else "")]
    for n, x in enumerate(items, 1):
        at = x.published_at or x.heard_at
        who = f"{x.platform} | {str(x.author or 'unknown')[:60]}"
        out.append(f"POST {n}, published {to_et(at):%Y-%m-%d %H:%M} ET:\n"
                   f"{prompts.fence(who)}\n{prompts.fence((x.text or x.headline or '')[:1500])}")
    return system, "\n\n".join([*out, POST_RULES])


def parse_posts(raw: Any, model: str, count: int) -> Optional[dict[int, Optional[tuple[Verdict, str]]]]:
    """The model's answers by position (from 0); a post whose own answer is unusable → None.
    None for all = not an answer, or one that names a post there is not, or the same one
    twice: then no number can be trusted."""
    rows = raw.get("posts") if isinstance(raw, Mapping) else None
    if not isinstance(rows, list):
        return None
    out: dict[int, Optional[tuple[Verdict, str]]] = {}
    for x in rows:
        n = x.get("n") if isinstance(x, Mapping) else None
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= count or n - 1 in out:
            return None
        out[n - 1] = parse_read(x, model)
    return out


def _all_usable(raw: Any, count: int) -> bool:
    got = parse_posts(raw, "", count)
    return got is not None and None not in got.values()        # (an empty list is an answer)


def macro_read(tri: Any) -> Optional[tuple[str, str]]:
    """News for the whole market, from a desk read that does not name Bitcoin: what
    pulls stocks pulls Bitcoin. Only a clue — the case decides."""
    if (getattr(tri, "market_wide", False) and tri.market_direction in ("up", "down")
            and tri.materiality >= MACRO_MIN):
        return tri.market_direction, f"news for the whole market, read {tri.market_direction}"
    return None


def desk_read(tri: Any, min_confidence: float = 0.6) -> Optional[tuple[str, str]]:
    """What a market-desk read says about Bitcoin → (direction, why), or None when it is
    not about Bitcoin, or less sure than the desk itself asks for. A fund it named itself
    comes before a sector it named."""
    for t in getattr(tri, "tickers", None) or []:
        if (t.ticker in FUNDS and not t.derived and t.direction in ("up", "down")
                and t.confidence >= min_confidence):
            return t.direction, t.why or f"the market desk read {t.ticker} {t.direction}"
    if tri.materiality < min_confidence:
        return None
    for rx in (NAMES_IT, CRYPTO):
        for s in getattr(tri, "sectors", None) or []:
            name = str(s.get("name") or "")
            if (rx.search(name) and not COMPANIES.search(name)
                    and s.get("direction") in ("up", "down")):
                return s["direction"], f"the market desk read {s['name']} {s['direction']}"
    return None


def repo_read(f: FlowItem) -> Optional[tuple[str, float, str, str]]:
    """What a repo-watch item says about Bitcoin → (direction, materiality, what, why):
    its strongest passing verdict whose main asset is Bitcoin. None = nothing."""
    best = None
    for st in f.steps:
        d = st.data or {}
        if (st.name == "verdict" and st.ok is True and NAMES_IT.search(str(d.get("asset") or ""))
                and d.get("stance") in ("bullish", "bearish") and d.get("is_new") is not False
                and (best is None or float(d.get("materiality") or 0) > best[1])):
            best = ("up" if d["stance"] == "bullish" else "down",
                    float(d.get("materiality") or 0), str(d.get("what") or ""), st.reason)
    return best


class BtcListener:
    def __init__(self, *, price: BtcPrice, forums: Forums, llm: Any, store: Any,
                 settings: Callable[[], ListenSettings],
                 clock: Callable[[], datetime] = _utcnow,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 cases: bool = False, book: Any = None, alerts: Any = None,
                 news: Optional[Newsrooms] = None, crowd: Optional[Crowd] = None,
                 fetch: Any = research.fetch_published_time):
        # ``cases`` False: an item with a direction goes straight to the price check
        self.cases, self.book, self._alerts, self._fetch = cases, book, alerts, fetch
        self.news, self.crowd = news, crowd
        self._judge: dict[str, FlowItem] = {}         # waiting for its case
        self._case_tries: dict[str, int] = {}
        self._case_next: dict[str, datetime] = {}     # item → when it is tried again
        self._post_tries: dict[str, int] = {}
        self._odd_next = False
        self._apart: set[str] = set()                 # … after an answer that could not be used
        self._posts_from = self._cases_from = datetime.min.replace(tzinfo=timezone.utc)
        self._case_at: dict[str, datetime] = {}       # direction → when a case was last built
        self.case: Optional[dict] = None              # the newest case, for the page
        self._posts: list[RawItem] = []
        self._post_ids: set[str] = set()
        self.heard_posts = self.read_posts_n = 0        # this run
        self.posts_waiting = self.case_waiting = ""   # why they are not read, when they are not
        self._alarm_at: Optional[datetime] = None
        self.alarm: Optional[dict] = None
        self._untold: list[tuple[datetime, dict, set[str]]] = []      # alerts to write, and who has it
        self.price, self.forums = price, forums
        self._llm, self._store, self._settings = llm, store, settings
        self._clock, self._sleep = clock, sleep
        self.items: dict[str, FlowItem] = {}          # id → item, this run
        self._rows: dict[str, dict] = {}              # id → saved row, the last 24 hours
        self._rows_loaded = False
        self._done: set[str] = set()                  # ids known to be saved already
        self._tries: dict[str, int] = {}
        self._cost: dict[str, float] = {}
        self._unsaved: dict[str, FlowItem] = {}
        self.running = False
        self.checked_at: Optional[datetime] = None
        self.waiting = ""                             # why a picked thread is not read yet
        self.errors: dict[str, str] = {}              # what is not working → its reason
        self._loaded_at: Optional[datetime] = None
        self._watched: dict[str, datetime] = {}       # pending item → when it was last checked
        self._not_fresh: set[str] = set()             # … that passed on a price not live enough
        self._missed: set[str] = set()                # pending items not watched all the time

    @property
    def last_error(self) -> Optional[str]:
        return " ".join(self.errors.values()) or None

    def _s(self) -> BtcSettings:
        return self._settings().btc

    # ------------------------------------------------------------- hearing --

    def _new(self, platform: str, key: str, headline: str, *, heard: datetime,
             published: Optional[datetime], url: Optional[str], author: Optional[str]) -> FlowItem:
        return FlowItem(id=flow_id(BTC, platform, key), ticker=BTC, day=to_et(heard).date(),
                        item=RawItem(platform=platform, item_key=key, headline=headline[:400],
                                     heard_at=heard, published_at=published, url=url,
                                     author=author))

    def on_desk(self, f: FlowItem, tri: Any) -> None:
        """The market desk found a post that matters. Nothing is fetched, nothing is
        asked again: its read is taken as it is."""
        got = desk_read(tri, self._settings().desk.min_ticker_confidence) if self.running else None
        if got is None and self.running and self.cases:
            got = macro_read(tri)
        if got is None:
            return
        it = f.item
        n = self._new(it.platform, it.item_key, it.headline, heard=it.heard_at,
                      published=it.published_at, url=it.url, author=it.author)
        v = Verdict(relevant=True, is_new=True, direction=got[0], sentiment=0.0,     # type: ignore[arg-type]
                    materiality=tri.materiality, gist=tri.gist, model=tri.model,
                    tier="gemini", confidence=0.0)
        self._take(n, "heard once, by the market desk", v, got[1])

    def on_repo(self, f: FlowItem) -> None:
        """The repo watch noted something. Its own record is not changed."""
        got = repo_read(f) if self.running else None
        if got is None:
            return
        direction, m, what, why = got
        it = f.item
        n = self._new(it.platform, it.item_key, what or it.headline, heard=it.heard_at,
                      published=it.published_at, url=it.url, author=it.author)
        v = Verdict(relevant=True, is_new=True, direction=direction, sentiment=0.0,  # type: ignore[arg-type]
                    materiality=m, gist=(what or it.headline)[:200], tier="gemini")
        self._take(n, "heard once, by the repo watch", v, why)

    def _take(self, f: FlowItem, source: str, v: Verdict, why: str,
              numbers: Optional[dict] = None) -> None:
        """An item with its read: on to the price check, or finished here."""
        if f.id in self.items or f.id in self._done:
            return
        now = self._clock()
        s = self._s()
        ok = (v.relevant and v.is_new and v.direction in ("up", "down")
              and v.materiality >= s.min_materiality)
        reason = ("not about bitcoin" if not v.relevant else "already public" if not v.is_new
                  else f"no clear direction (m={v.materiality:.2f})" if v.direction == "none"
                  else f"m={v.materiality:.2f}: {why or v.gist}")
        f.steps += [Step("filter", True, source, now, data=numbers or {}),
                    Step("verdict", ok, reason, now, cost_usd=f.cost_usd,
                         data={"materiality": v.materiality, "direction": v.direction,
                               "confidence": v.confidence, "gist": v.gist, "why": why,
                               "model": v.model})]
        f.verdict, f.direction = v, v.direction
        if not ok:
            f.outcome = "weak"
        self.items[f.id] = f
        # A price check started now would pin whatever Bitcoin does next on news the market
        # has had for hours: without any news the price rule passes about one time in five.
        age = f.item.heard_at - (f.item.published_at or f.item.heard_at)
        old = age > timedelta(minutes=s.fresh_min)
        if old and not ok:
            f.steps[0].data["age_min"] = int(age.total_seconds() // 60)    # no clue for a case
        if ok and old:
            mins = int(age.total_seconds() // 60)
            said = f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"
            self._finish(f, "noted", f"no signal: old news, published {said} before it was heard "
                         f"(at most {s.fresh_min} min counts)", ok=False, data={"age_min": mins})
        elif ok and self.cases:
            self._ask_case(f)
        elif not ok and not old and self._gathers(f):
            f.outcome = "pending"                  # small, but not alone: worth a case
            self._ask_case(f)
        elif ok:
            heard = f.item.heard_at
            fresh = (now - heard).total_seconds() <= min(HANDOVER_S, s.confirm_min * 30)
            self._watched[f.id] = now if fresh else heard
        else:
            self._unsaved[f.id] = f

    # ---------------------------------------------------- posts and headlines --

    def on_post(self, item: RawItem) -> None:
        """A post of one of its accounts, or a headline tagged with the coin. Queued;
        read by ``_post_loop``. Never raises, never waits."""
        if not self.running or not self.cases:
            return
        fid = flow_id(BTC, item.platform, item.item_key)
        if fid in self._post_ids or fid in self._done:
            return
        self._post_ids.add(fid)
        self.heard_posts += 1
        words = re.sub(r"https?://\S+|@\w+", " ", item.text or item.headline or "")
        if len(" ".join(words.split())) < POST_MIN_CHARS:
            return
        self._posts.append(item)
        if len(self._posts) > MAX_QUEUE:
            self._posts.pop(0)

    def _posts_gap(self, now: datetime) -> float:
        """Seconds to the next call for posts. When a third of the day's calls is left it is
        spread over the day: a busy morning never leaves the night unheard."""
        s, left = self._s(), None
        try:
            left = self._llm.btc_left().get("posts")
        except Exception:                                         # noqa: BLE001
            pass
        gap = s.posts_gap_min * 60.0
        if left is not None and left <= s.posts_daily // 3:
            et = to_et(now)
            day = 86400 - (et.hour * 3600 + et.minute * 60 + et.second)
            gap = max(gap, min(POST_LATEST_S, s.fresh_min * 50.0, day / max(left, 1)))
        return gap

    def _post_id(self, x: RawItem) -> str:
        return flow_id(BTC, x.platform, x.item_key)

    def _tries_of(self, x: RawItem) -> int:
        return self._post_tries.get(self._post_id(x), 0)

    def _again(self, x: RawItem) -> bool:
        """It failed: back in the queue, behind the others. → False when it had its tries."""
        n = self._tries_of(x) + 1
        if n >= POST_TRIES:
            self._post_tries.pop(self._post_id(x), None)
            return False
        self._post_tries[self._post_id(x)] = n
        self._posts.append(x)
        return True

    async def read_posts(self) -> bool:
        """Read the waiting posts, oldest first, in one call: at once after a quiet time,
        else ``posts_gap_min`` after the last. → False when nothing was read."""
        now = self._clock()
        late = timedelta(minutes=self._s().fresh_min)
        self._apart &= set(self._post_tries)
        for x in [x for x in self._posts if now - x.heard_at > late]:
            self._posts.remove(x)                  # waited too long: nobody trades on it now
            self._post_tries.pop(self._post_id(x), None)
        if not self._posts:
            self.posts_waiting = ""
            return False
        if now < self._posts_from:
            return False
        # Those behind an answer that could not be used (or a second failure) are asked apart,
        # in a small group, at last alone: the one that breaks it never takes others with it.
        # The rest goes first, and then one group of those at once: neither waits for the other
        odd = [x for x in self._posts if self._post_id(x) in self._apart]
        batch = [x for x in self._posts if self._post_id(x) not in self._apart][:POSTS_PER_CALL]
        if odd and (self._odd_next or not batch):
            n = self._tries_of(odd[0])
            batch = [x for x in odd if self._tries_of(x) == n][:1 if n >= POST_TRIES - 1 else POSTS_PER_CALL // 5]
            odd = []
        self._odd_next = False
        token = CURRENT_ITEM.set(self._post_id(batch[0]) if len(batch) == 1 else None)
        try:
            raw, model, err, cost = await self._llm.btc_post_json(
                *posts_prompt(batch, now, self._s().background_at(now)), POSTS_SCHEMA,
                usable=lambda d: _all_usable(d, len(batch)))
        finally:
            CURRENT_ITEM.reset(token)
        if err in HOLDS and not cost:              # (billed: it was asked, and failed)
            self.posts_waiting = HOLDS[err].replace("for Bitcoin", "for Bitcoin's posts")
            self._posts_from = now + timedelta(seconds=HOLD_S)
            return False
        self.posts_waiting = ""
        got = parse_posts(raw, model, len(batch)) if err is None else None
        self._posts = [x for x in self._posts if all(x is not y for y in batch)]
        if got is None:
            bad = err is None or err == "bad llm output"     # (an outage is nobody's fault)
            self._apart |= {self._post_id(x) for x in batch if bad or self._tries_of(x)}
            again = [x for x in batch if self._again(x)]
            self.errors["posts"] = (f"The last posts could not be read ({err or 'an unusable answer'})"
                                    + ("; they are tried again." if again else "."))
            self._posts_from = self._clock() + timedelta(seconds=max(POST_AGAIN_S, self._posts_gap(now)))
            return False
        self.errors.pop("posts", None)
        self._odd_next = bool(odd)
        self._posts_from = now if odd else now + timedelta(seconds=self._posts_gap(now))
        self.read_posts_n += len(batch)
        share = float(cost or 0.0) / len(batch)
        for i, item in enumerate(batch):
            if i in got and got[i] is None:        # its own answer is unusable
                self._apart.add(self._post_id(item))
                self._again(item)
                continue
            self._post_tries.pop(self._post_id(item), None)
            v, why = got.get(i) or (None, "")
            if v is None or not v.relevant or v.direction not in ("up", "down"):
                continue                           # only counted
            f = self._new(item.platform, item.item_key, item.headline, heard=item.heard_at,
                          published=item.published_at, url=item.url, author=item.author)
            f.cost_usd = share
            try:
                self._take(f, "one of Bitcoin's X accounts" if item.platform == "x"
                           else "a crypto newsroom" if item.platform == "news"
                           else "a headline tagged Bitcoin", v, why)
            except Exception as e:                                # noqa: BLE001
                self.errors["posts"] = f"A post could not be taken on ({type(e).__name__})."
                log.exception("btc: a post could not be taken on")
        return True

    async def _news_loop(self) -> None:
        while True:
            try:
                for x in await self.news.check(timedelta(minutes=self._s().fresh_min)):
                    self.on_post(x)
                self.errors.pop("news", None)
            except Exception as e:                                # noqa: BLE001
                self.errors["news"] = f"Reading the newsrooms failed ({type(e).__name__})."
            await self._sleep(FEED_S)

    async def _crowd_loop(self) -> None:
        while True:
            try:
                await self.crowd.check()
                self.errors.pop("crowd", None)
            except Exception as e:                                # noqa: BLE001
                self.errors["crowd"] = f"Reading how the crowd is placed failed ({type(e).__name__})."
            await self._sleep(CROWD_S)

    async def _post_loop(self) -> None:
        while True:
            try:
                await self.read_posts() if self._rows_loaded else None
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self.errors["posts"] = f"Reading the posts failed ({type(e).__name__})."
                self._posts_from = self._clock() + timedelta(seconds=POST_AGAIN_S)
                log.warning("btc: the posts could not be read: %s", type(e).__name__)
            await self._sleep(TICK_S)

    # ------------------------------------------------------------- the case --

    def _clues(self) -> list[btc_case.Clue]:
        return btc_case.clues_of(self.rows(), day_ago(self._clock()))

    def _gathers(self, f: FlowItem) -> bool:
        """A small clue that is not alone: enough different voices the same way lately."""
        v, s, now = f.verdict, self._s(), self._clock()
        if (not self.cases or v is None or not v.relevant or not v.is_new
                or v.direction not in ("up", "down") or v.materiality < btc_case.MIN_CLUE):
            return False
        last = self._case_at.get(v.direction)
        if last is not None and now - last < timedelta(minutes=s.gather_min):
            return False                            # these voices had their case already
        return btc_case.houses(btc_case.gathering(self._clues(), v.direction, now,
                                                  s.gather_min)) >= s.gather_voices

    def _ask_case(self, f: FlowItem) -> None:
        s, now = self._s(), self._clock()
        last = self._case_at.get(str(f.direction))
        if (last is not None and now - last < timedelta(minutes=s.case_gap_min)
                and (f.verdict is None or f.verdict.materiality < s.strong_clue)):
            self._finish(f, "noted", f"kept as a clue: a case for {f.direction} was built at "
                         f"{to_et(last):%H:%M} ET", ok=False, data={"clue": True})
            return
        self._case_at[str(f.direction)] = now
        self._judge[f.id] = f

    def _price_words(self) -> str:
        """The last hours' moves, and how the crowd is placed."""
        now, out = self._clock(), []
        for h in (1, 4):
            r = self.price.reading(now - timedelta(hours=h), 15)
            if r is not None:
                out.append(f"{r.move_pct:+.2f}% in {h} h")
        day = self.price.day_change()[0]
        if day is not None:
            out.append(f"{day:+.2f}% in 24 h")
        last = self.price.last
        head = f"Bitcoin's price now: ${last.price:,.0f}" if last is not None else "Price unknown"
        crowd = self.crowd.words() if self.crowd is not None else ""
        known = self._s().background_at(now)
        return (f"{head} ({', '.join(out)})." if out else f"{head}.") + (
            f" What it has been moving on: {known}" if known else "") + (
            f" The crowd: {crowd}." if crowd else "")

    async def judge_next(self) -> bool:
        """Build the case of the oldest waiting item. → False when none can be built now."""
        if not self._judge:
            self.case_waiting = ""
            return False
        s, now = self._s(), self._clock()
        fid = next((k for k, x in self._judge.items()
                    if now - x.item.heard_at > timedelta(minutes=s.fresh_min)
                    or (now >= self._cases_from and now >= self._case_next.get(k, now))), None)
        if fid is None:
            return False
        f = self._judge[fid]
        if now - f.item.heard_at > timedelta(minutes=s.fresh_min):
            self._forget(fid)
            self._finish(f, "noted", "kept as a clue: no case was built in time"
                         + (f" ({self.case_waiting})" if self.case_waiting else ""),
                         ok=False, data={"clue": True})
            return True
        clues = self._clues()
        words = self._price_words()
        trigger = f"{btc_case.voice_of(f.item.platform, f.item.author)}: {f.item.headline}"
        token = CURRENT_ITEM.set(fid)
        try:
            raw, err, cost = await self._llm.btc_case_json(
                btc_case.search_prompt(trigger, clues, words, now),
                lambda note, links: btc_case.judge_prompt(note, links, trigger, clues, words),
                btc_case.CASE_SCHEMA)
        finally:
            CURRENT_ITEM.reset(token)
        if err in CASE_HOLDS:
            self.case_waiting = CASE_HOLDS[err]
            self._cases_from = now + timedelta(seconds=HOLD_S)
            return False
        self.case_waiting = ""
        f.cost_usd += float(cost or 0.0)
        case = None
        if err is None and isinstance(raw, Mapping):
            try:
                sources = await self._checked(raw, now)
                case = btc_case.weigh(raw, clues, sources, strong=s.strong_clue)
            except Exception as e:                                # noqa: BLE001
                err = f"the answer could not be checked ({type(e).__name__})"
                log.warning("btc: a case could not be checked: %s", type(e).__name__)
        if fid not in self._judge:
            return True                            # listening stopped meanwhile
        if case is None:
            n = self._case_tries[fid] = self._case_tries.get(fid, 0) + 1
            if n < MAX_TRIES:
                then = self._clock()
                self._case_next[fid] = then + timedelta(seconds=CASE_AGAIN_S[n - 1])
                # an outage is not asked by every waiting item in turn
                self._cases_from = then + timedelta(seconds=CASE_AGAIN_S[0])
                return False
            self._forget(fid)
            f.steps.append(Step("case", None, err or "an unusable answer", self._clock()))
            self._finish(f, "error", "no signal: the case could not be built", ok=False)
            return True
        self._forget(fid)
        self._decide(f, case)
        return True

    def _forget(self, fid: str) -> None:
        for d in (self._judge, self._case_tries, self._case_next):
            d.pop(fid, None)

    async def _checked(self, raw: Mapping, now: datetime) -> list[dict]:
        """The evidence whose page exists and was published in the last 24 hours."""
        found: dict[str, Mapping] = {}
        real: dict[str, str] = {}                  # a page's real address → the link given for it
        src = []
        ev = raw.get("evidence")
        for e in (ev if isinstance(ev, list) else [])[:10]:
            if (not isinstance(e, Mapping) or not str(e.get("url") or "").startswith(("http://", "https://"))
                    or not btc_case._site(str(e["url"])[:500]) or str(e["url"])[:500] in found):
                continue
            at = research.parse_dt(str(e.get("published_at") or ""))
            found[str(e["url"])[:500]] = e
            src.append(research.RawSource(
                url=str(e["url"])[:500], publisher=str(e.get("publisher") or "")[:80],
                claimed=at[0] if at else None, claimed_precise=bool(at and at[1]),
                quote=str(e.get("quote") or "")[:300]))
        since = day_ago(now)

        async def fetch(url: str) -> Any:
            page = await self._fetch(url)
            if page is not None and page.final_url:
                real.setdefault(page.final_url, url)               # a search result's real address
            return page
        kept, _, _ = await research.verify_sources(src, since, now, fetch)
        out: dict[str, dict] = {}                  # two links to one page are one
        for k in kept:
            e = found.get(k.url) or found.get(real.get(k.url, ""))
            if e is None or k.published_at is None or k.published_at < since:
                continue
            out.setdefault(k.url, {
                "url": k.url, "publisher": k.publisher, "published_at": k.published_at.isoformat(),
                "what": " ".join(str(e.get("what") or "").split())[:200],
                "direction": e.get("direction") if e.get("direction") in ("up", "down") else "none",
                "verified": btc_case.counts({"url": k.url, "verified": k.verified})})
        return list(out.values())

    def _decide(self, f: FlowItem, c: btc_case.Case) -> None:
        s, now = self._s(), self._clock()
        ok = c.direction in ("up", "down") and c.conviction >= s.case_min
        said = (f"{c.direction}, conviction {c.conviction:.0%} ({s.case_min:.0%} needed), "
                f"{len(c.voices)} for, {len(c.against)} against: {c.thesis}"
                if c.direction != "none" else f"no direction: {c.thesis}")
        if c.limits:
            said += f" — held down: {'; '.join(c.limits)}"
        f.steps.append(Step("case", ok, said, now, cost_usd=f.cost_usd, data=c.data()))
        self.case = {**c.data(), "at": now.isoformat(), "item_id": f.id, "passed": ok,
                     "about": (f.verdict.gist if f.verdict else "") or f.item.headline}
        self._case_at[c.direction] = now
        if not ok:
            self._finish(f, "noted", "no signal: the case is not strong enough", ok=False,
                         data={"clue": True})
            return
        f.direction = c.direction                     # type: ignore[assignment]
        quick = (now - f.item.heard_at).total_seconds() <= min(HANDOVER_S, s.confirm_min * 30)
        self._watched[f.id] = now if quick else f.item.heard_at     # not watched while it waited

    async def _case_loop(self) -> None:
        while True:
            try:
                more = await self.judge_next() if self._rows_loaded else False
                self.errors.pop("case", None)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                more = False
                self.errors["case"] = f"Building a case failed ({type(e).__name__})."
                log.warning("btc: a case failed: %s", type(e).__name__)
            await self._sleep(1.0 if more else TICK_S)

    # ------------------------------------------------------ the price itself --

    def watch_move(self) -> None:
        """A sharp move: an alert at once, and the question why."""
        s, now = self._s(), self._clock()
        if self._alarm_at is not None and now - self._alarm_at < timedelta(minutes=s.alarm_gap_min):
            return
        r = self.price.reading(now - timedelta(minutes=s.alarm_min), s.alarm_min)
        if r is None or abs(r.move_pct) < s.alarm_pct:
            return
        # told before a restart: the saved move counts as well
        last = max((str(x.get("heard_at")) for x in self.rows() if x.get("platform") == "price"),
                   default=None)
        if last is not None and now - datetime.fromisoformat(
                last.replace("Z", "+00:00")) < timedelta(minutes=s.alarm_gap_min):
            return
        self._alarm_at = now
        d = "up" if r.move_pct > 0 else "down"
        vol = f" on {r.volume_x:.1f}x normal volume" if r.volume_x is not None else ""
        text = f"Bitcoin moved {r.move_pct:+.1f}% in {s.alarm_min} minutes to ${r.price:,.0f}{vol}"
        self.alarm = {"at": now.isoformat(), "move_pct": r.move_pct, "price": r.price,
                      "volume_x": r.volume_x}
        heard = [f"- {to_et(c.at):%H:%M} {c.voice}: {c.gist} ({c.direction})"
                 for c in self._clues()[-6:]]
        crowd = self.crowd.words() if self.crowd is not None else ""
        self._tell("warning", text, f"{text}.\n\n" + (f"The crowd: {crowd}.\n\n" if crowd else "") + "This is a warning, not a signal: over the last year such moves "
                   "went on and turned back about equally often. The reason is being looked for.\n\n"
                   "Heard in the last 24 hours:\n" + ("\n".join(heard) or "- nothing with a direction"),
                   price=r.price)
        f = self._new("price", f"move-{int(now.timestamp())}", text, heard=now, published=now,
                      url=None, author=None)
        v = Verdict(relevant=True, is_new=True, direction=d, sentiment=0.0,      # type: ignore[arg-type]
                    materiality=s.strong_clue, gist=text, tier="gemini")
        self._take(f, "Bitcoin's own price", v, "the price moved sharply; the reason is searched for")

    def _tell(self, kind: str, title: str, text: str, **more: Any) -> None:
        """An alert, written by ``_alert_loop``. At most one warning in ``alarm_gap_min`` and
        one signal a case: no other limit is needed."""
        now = self._clock()
        if self._alerts is not None:
            self._untold.append((now, {"kind": kind, "title": title, **more, "text":
                                       f"{to_et(now):%a %b %d, %I:%M %p} ET\n\n{text}"}, set()))

    async def send_alerts(self) -> None:
        """Every waiting alert once. One that cannot be written holds up only the later ones of
        its kind: an older signal must never take a newer one's place."""
        held: set[str] = set()
        for entry in list(self._untold):
            at, alert, told = entry
            if alert["kind"] in held:
                continue
            done = (self._clock() - at).total_seconds() > ALERT_MAX_AGE_S[alert["kind"]]
            if not done:
                try:
                    done, why = await asyncio.wait_for(self._alerts.send(alert, at, told), 60.0)
                except asyncio.CancelledError:
                    raise
                except Exception as e:                            # noqa: BLE001
                    why = type(e).__name__
                if why:
                    self.errors["alert"] = (f"The last alert had a fault: {why}"
                                            + ("." if done else "; it is tried again."))
                else:
                    self.errors.pop("alert", None)
            if not done:
                held.add(alert["kind"])
            else:
                self._untold = [x for x in self._untold if x is not entry]
                if not self._untold and not told:
                    self.errors.pop("alert", None)         # dropped for its age

    async def _alert_loop(self) -> None:
        while True:
            await self.send_alerts()
            await self._sleep(60.0 if self._untold else TICK_S)

    def _signalled(self, f: FlowItem, side: str, price: float, late: bool, hint: str) -> None:
        c = next((x.data for x in reversed(f.steps) if x.name == "case"), {})
        why = str(c.get("thesis") or (f.verdict.gist if f.verdict else ""))
        t = self.book.signal(side, price, self._clock(), why, f.id, c) if self.book is not None else None
        lines = [f"{side.upper()} Bitcoin at ${price:,.0f}.", "",
                 f"{'May be late' if late else 'How far along'}: {hint}.", "", f"Why: {why}"]
        if c:
            lines += [f"Conviction: {c['conviction']:.0%}", f"For: {', '.join(c['voices'])}",
                      f"Against: {', '.join(c['against']) or 'nobody'}", f"Wrong if: {c['wrong_if']}", ""]
            lines += [f"- {'' if e['direction'] == c['direction'] else 'AGAINST: ' if e['direction'] != 'none' else 'neither way: '}"
                      f"{e['what']} ({e['publisher']}{'' if e['verified'] else ', date not checked'}) "
                      f"{e['url']}" for e in c["evidence"]]
        lines += ["", "Booked as a test trade only." if t is not None else
                  "No test trade was booked: one this way is open already, or the trades could not be read.",
                  "Whether these signals earn anything has not been proven yet."]
        self._tell("signal", f"Bitcoin {side.upper()} at ${price:,.0f}{' (may be late)' if late else ''}", "\n".join(lines), side=side,
                   price=price, score=100 * float(c.get("conviction") or 0))

    # -------------------------------------------------------- the forums --

    async def check_forums(self) -> None:
        s = self._s()
        await self._load_rows()
        threads = await self.forums.check(s.max_age_h)
        self.waiting = ""
        if not self._rows_loaded:            # what was read before is not known: read nothing
            self.waiting = "what was read before could not be looked up"
            return
        if not await self._llm.btc_ready():
            self.waiting = HOLDS[READS_UNKNOWN] if threads else ""
            return
        # a thread nobody has read yet comes before one whose author wrote again
        for t, before in sorted(((t, self._read_before(t)) for t in threads),
                                key=lambda x: bool(x[1])):
            fid = flow_id(BTC, t.place, t.key)
            if fid in self.items or fid in self._done or len(before) > REREADS:
                continue
            known = await self._store.item_known(fid)
            if known is None:
                self.waiting = "what was read before could not be looked up"
                break
            if known:
                self._done.add(fid)
                continue
            old = [n for n in (max(before, default=None),
                               t.old_to(self._clock() - timedelta(minutes=s.fresh_min)))
                   if n is not None]
            if not await self._read(t, fid, max(old, default=None)):
                break
        self.checked_at = self._clock()

    def _same_thread(self, platform: str, key: str) -> list[dict]:
        root = thread_of(key)[0]
        return [r for r in self.rows() if r.get("platform") == platform
                and thread_of(r.get("item_key"))[0] == root]

    def _read_before(self, t: Thread) -> list[int]:
        """How far this thread was read already: one post number per read (one the model
        never answered does not count)."""
        if t.place != "delving":
            return []
        return [thread_of(r["item_key"])[1] for r in self._same_thread(t.place, t.key)
                if any(st.get("name") == "verdict" and st.get("ok") is not None
                       for st in r.get("steps") or [])]

    async def _read(self, t: Thread, fid: str, read_to: Optional[int] = None) -> bool:
        """One model read. → False when nothing more can be read now."""
        now = self._clock()
        system, user = read_prompt(t, now, read_to)
        token = CURRENT_ITEM.set(fid)
        try:
            raw, model, err, cost = await self._llm.btc_json(system, user, SCHEMA)
        finally:
            CURRENT_ITEM.reset(token)
        if err in HOLDS:
            self.waiting = HOLDS[err]
            return False
        self._cost[fid] = self._cost.get(fid, 0.0) + float(cost or 0.0)
        got = parse_read(raw, model) if err is None else None
        f = self._new(t.place, t.key, t.title, heard=now, published=t.published_at, url=t.url,
                      author=t.author or None)
        if got is None:
            n = self._tries[fid] = self._tries.get(fid, 0) + 1
            if n < MAX_TRIES:
                self.waiting = f"no answer from the AI yet ({err or 'an unusable answer'})"
                return True
            f.cost_usd, f.outcome = self._cost.pop(fid), "error"
            f.steps = [Step("filter", True, t.why, now, data=t.numbers),
                       Step("verdict", None, err or "an unusable answer", now, cost_usd=f.cost_usd)]
            self.items[fid] = self._unsaved[fid] = f
            self._tries.pop(fid, None)
            return True
        self._tries.pop(fid, None)
        f.cost_usd = self._cost.pop(fid)
        self._take(f, t.why, got[0], got[1], t.numbers)
        return True

    # ------------------------------------------------- price and volume --

    def _finish(self, f: FlowItem, outcome: str, reason: str, *, ok: bool,
                data: Optional[dict] = None) -> None:
        f.outcome = outcome
        f.steps.append(Step("decision", ok, reason, self._clock(), data=data or {}))
        self._unsaved[f.id] = f

    @staticmethod
    def _signals(rows: list[dict]) -> list[tuple[datetime, str]]:
        """(when, "buy" | "sell") of every signal in these rows, oldest first."""
        return sorted((datetime.fromisoformat(st["at"]), st["data"]["signal"])
                      for r in rows for st in r.get("steps") or []
                      if st.get("name") == "decision"
                      and (st.get("data") or {}).get("signal") in ("buy", "sell"))

    def _given(self, f: FlowItem, side: str, since: datetime) -> Optional[datetime]:
        """When this same signal was already given: the newest one is this side, and it is
        still fresh or this very thread gave this side before. After the opposite side the
        page shows the opposite, so the signal is a new one."""
        got = self._signals(self.rows())
        if not got or got[-1][1] != side:
            return None
        if got[-1][0] >= since:
            return got[-1][0]
        same = [at for at, sd in self._signals(self._same_thread(
            f.item.platform, f.item.item_key)) if sd == side]
        return same[-1] if same else None

    def _overtaken(self, f: FlowItem) -> bool:
        """All the news, weighed again since, now says the opposite. The sides are weighed in
        the case and nowhere else (owner, 2027-01-02): a post against it that waits for its
        case, got none or had a weak one stops nothing. (Without cases: newer news that
        passed its reading; old news read late does not count.)"""
        other = "down" if f.direction == "up" else "up"
        if self.cases:
            mine = max((st.at for st in f.steps if st.name == "case" and st.ok), default=None)
            return mine is not None and any(
                r.get("direction") == other and st.get("name") == "case" and st.get("ok")
                and datetime.fromisoformat(st["at"]) > mine
                for r in self.rows() for st in r.get("steps") or [])
        return any(datetime.fromisoformat(r["heard_at"]) > f.item.heard_at
                   and r.get("direction") == other and r.get("outcome") != "noted"
                   and any(st.get("name") == "verdict" and st.get("ok")
                           for st in r.get("steps") or [])
                   for r in self.rows())

    def _hint(self, f: FlowItem) -> tuple[bool, str, dict]:
        """How far along is the move? → (may it be late, in words, what was measured). Told
        with the signal. Late: the volume burst came around the news, a while ago, and little
        is traded now against it; or half of what such news is worth has happened."""
        s, up = self._s(), f.direction == "up"
        at = min(f.item.published_at or f.item.heard_at, f.item.heard_at)     # (a feed may date ahead)
        b, r = self.price.burst(at - timedelta(minutes=30)), self.price.reading(at, 1)
        want = next((x.data.get("expected_pct") for x in reversed(f.steps) if x.name == "case"), None)
        done = None if r is None else r.move_pct if up else -r.move_pct
        late, words = False, []
        if b is not None:
            gone = (b.peak_x >= s.burst_x and b.quiet_min >= s.burst_min
                    and b.now_x <= b.peak_x / s.burst_x)
            late = gone
            words.append(f"volume peaked at {b.peak_x:g}x normal at {to_et(b.peak_at):%H:%M} ET and is "
                         f"{b.now_x:g}x now" + (f", quiet for {b.quiet_min} min" if gone else ""))
        if done is not None:
            late = late or bool(want and done >= want * s.spent_share)
            words.append(f"{r.move_pct:+.2f}% since it was published"
                         + (f", of about {want:g}% such news is worth" if want else ""))
        return late, "; ".join(words) or "how far along it is could not be measured", {
            "late": late, "burst_x": b.peak_x if b else None, "burst_now_x": b.now_x if b else None,
            "quiet_min": b.quiet_min if b else None, "since_published_pct": r.move_pct if r else None,
            "expected_pct": want}

    def _is_fresh(self, f: FlowItem) -> bool:
        if self.price.fresh():
            return True
        self._not_fresh.add(f.id)
        return False

    def settle(self) -> None:
        """Every item being checked against Bitcoin's price and volume now."""
        s, now = self._s(), self._clock()
        waiting = [x for x in self.items.values() if x.outcome == "pending" and x.id not in self._judge]
        ids = {x.id for x in waiting}
        self._missed &= ids
        self._not_fresh &= ids
        self._watched = {k: v for k, v in self._watched.items() if k in ids}
        for f in waiting:
            up = f.direction == "up"
            r = self.price.reading(f.item.heard_at, s.volume_min)
            late = now - f.item.heard_at >= timedelta(minutes=s.confirm_min)
            data: dict = {}
            if (now - self._watched.get(f.id, f.item.heard_at)).total_seconds() > GAP_S:
                self._missed.add(f.id)
            if r is not None and r.volume_x is not None:
                self._watched[f.id] = now
            if r is not None:
                data = {"price": r.price, "ref": r.ref, "move_pct": r.move_pct,
                        "recent_pct": r.recent_pct, "volume_x": r.volume_x, "source": self.price.venue.name,
                        "after_s": int((now - f.item.heard_at).total_seconds())}
                # two minutes at least: one trade in the first seconds is not volume
                if (r.minutes >= 2 and r.volume_x is not None and r.volume_x >= s.volume_x
                        and (r.move_pct if up else -r.move_pct) >= s.move_pct
                        # the volume must come WITH the move: heavy selling never confirms
                        # an older "up" that is merely still above its starting price
                        and (r.recent_pct if up else -r.recent_pct) >= s.move_pct / 2
                        and not late and not self._overtaken(f)
                        and self._is_fresh(f)):
                    said = (f"the price moved {r.move_pct:+.2f}% since it was heard, on "
                            f"{r.volume_x:.1f}x normal volume")
                    late, hint = False, ""
                    if self.cases:
                        try:
                            late, hint, used = self._hint(f)
                            data.update(used)
                        except Exception as e:                    # noqa: BLE001
                            hint = "how far along it is could not be measured"     # never in the way
                            log.warning("btc: the hint failed: %s", type(e).__name__)
                        said += f"; {'MAY BE LATE: ' if late else ''}{hint}"
                    f.steps.append(Step("stock", True, said, now, data=data))
                    side = "buy" if up else "sell"
                    prev = self._given(f, side, now - timedelta(minutes=s.quiet_min))
                    if prev is not None:
                        self._finish(f, "repeat", f"{side.upper()} was already given at "
                                     f"{to_et(prev):%H:%M} ET; this supports it", ok=False)
                    else:
                        self._finish(f, "would_trade", f"{side.upper()} Bitcoin at "
                                     f"${r.price:,.0f}: {said}", ok=True,
                                     data={"signal": side, **data})
                        self._signalled(f, side, r.price, late, hint)
                    continue
            if late:
                if f.id in self._not_fresh:
                    f.steps.append(Step("stock", None, "price and volume followed, but not on the live "
                                        "trade stream: too old to act on", now, data=data))
                    self._finish(f, "error", "no signal: no live trade stream when it was confirmed",
                                 ok=False)
                    continue
                if r is None:
                    f.steps.append(Step("stock", None, "no live Bitcoin price to check it with",
                                        now))
                    self._finish(f, "error", "no signal: Bitcoin's price could not be read",
                                 ok=False)
                    continue
                if f.id in self._missed:
                    f.steps.append(Step("stock", None, "the price and its normal volume could not "
                                        "be watched the whole time", now, data=data))
                    self._finish(f, "error", "no signal: not checked in time", ok=False)
                    continue
                vol = ("its normal volume is not known" if r.volume_x is None
                       else f"{r.volume_x:.1f}x normal volume")
                f.steps.append(Step("stock", False, f"after {s.confirm_min} min the price was "
                                    f"{r.move_pct:+.2f}% ({s.move_pct:g}% needed), {vol} "
                                    f"({s.volume_x:g}x needed)", now, data=data))
                self._finish(f, "unconfirmed", "no signal: the news, weighed again, now says the opposite"
                             if self._overtaken(f) else
                             "no signal: price and volume did not follow", ok=False)

    async def save(self) -> None:
        for fid, f in list(self._unsaved.items()):
            if await self._store.save_item(f):
                self._unsaved.pop(fid, None)
                self._done.add(fid)
                self.errors.pop("save", None)
            else:
                self.errors["save"] = "A finished item could not be saved; it is tried again."
                # one failure is enough for this round; the next begins with another item
                if self._unsaved.pop(fid, None) is not None:
                    self._unsaved[fid] = f
                return

    def _trim(self) -> None:
        cut = day_ago(self._clock())
        for fid, f in list(self.items.items()):
            if f.item.heard_at < cut and f.outcome != "pending" and fid not in self._unsaved:
                del self.items[fid]                    # (its id stays known: _done)
        self._rows = {k: r for k, r in self._rows.items()
                      if str(r.get("heard_at") or "") >= cut.isoformat()}

    # ------------------------------------------------------------- running --

    async def _load_rows(self) -> None:
        """The last 24 hours' saved items, once: a restart does not empty the pane, and
        does not give the same signal again."""
        if self._rows_loaded:
            return
        now = self._clock()
        rows = await self._store.items(ticker=BTC, since_day=to_et(day_ago(now)).date(),
                                       limit=KEEP_ITEMS)
        if rows is None:
            self.errors["load"] = ("What was heard before could not be read from the database: "
                                   "no signal can be given until it is.")
            return
        self.errors.pop("load", None)
        self._rows_loaded, self._loaded_at = True, now
        for r in rows:
            if isinstance(r, dict) and r.get("id"):
                fid = str(r["id"])
                self._rows[fid] = r
                self._done.add(fid)
                # saved is final: a copy still held here never replaces it
                self.items.pop(fid, None)
                self._unsaved.pop(fid, None)
        self._trim()

    async def _forum_loop(self) -> None:
        while True:
            try:
                await self.check_forums()
                self.errors.pop("forums", None)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self.errors["forums"] = f"The forum check failed ({type(e).__name__})."
                log.warning("btc: forum check failed: %s", type(e).__name__)
            await self._sleep(float(self._s().check_s))

    async def _settle_loop(self) -> None:
        while True:
            await self._load_rows()
            # no signal before the last day's signals are known (never the same one twice)
            if self._rows_loaded:
                if self.cases:
                    self.watch_move()
                self.settle()
                if self.book is not None:
                    self.book.tick(self.price.last.price if self.price.live() else None,
                                   self._clock())
                self._trim()
            await self._sleep(TICK_S)

    async def _save_loop(self) -> None:
        """Apart from the settling: a slow database never delays a price check."""
        while True:
            if self._rows_loaded:
                await self.save()
            if self.book is not None and await self.book.load():
                await self.book.save()
            await self._sleep(TICK_S)

    async def run(self) -> None:
        """Until cancelled. When one part breaks, all stop and the service starts it
        again. What was still being checked at a stop is closed as that."""
        self.running = True
        self._rows_loaded = False         # another engine may have run it meanwhile
        if self.book is not None:
            self.book.restart()
        stopped = False
        tasks = [asyncio.create_task(c, name=f"pa.listen.btc.{n}") for n, c in (
            ("price", self.price.run()), ("forums", self._forum_loop()),
            ("settle", self._settle_loop()), ("save", self._save_loop()),
            *((("news", self._news_loop()),) if self.cases and self.news is not None else ()),
            *((("crowd", self._crowd_loop()),) if self.cases and self.crowd is not None else ()),
            *((("posts", self._post_loop()), ("case", self._case_loop()),
               ("alert", self._alert_loop())) if self.cases else ()))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in tasks:
                if t.done():
                    t.result()
        except asyncio.CancelledError:
            stopped = True
            raise
        finally:
            self.running, loaded = False, self._rows_loaded
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if stopped:
                self._judge.clear()
                self._posts.clear()
            for f in [x for x in self.items.values() if stopped and x.outcome == "pending"]:
                self._finish(f, "unconfirmed", "session ended — Bitcoin listening stopped before "
                             "the price check was finished", ok=False)
            if self.book is not None:
                try:
                    await asyncio.wait_for(self.book.save(), STOP_SAVE_S)
                except Exception as e:                            # noqa: BLE001
                    log.warning("btc: a test trade could not be saved at the stop (%s)", type(e).__name__)
            if loaded:
                try:                      # what is left stays here for the next start
                    await asyncio.wait_for(self.save(), STOP_SAVE_S)
                except Exception as e:                            # noqa: BLE001
                    log.warning("btc: the last items could not be saved at the stop (%s)",
                                type(e).__name__)

    # ------------------------------------------------------------ the page --

    def rows(self) -> list[dict]:
        """The last 24 hours, newest first (this run's own copies win)."""
        cut = day_ago(self._clock()).isoformat()
        by = {**self._rows, **{k: item_row(f) for k, f in self.items.items()}}
        return sorted((r for r in by.values() if str(r.get("heard_at") or "") >= cut),
                      key=lambda r: str(r.get("heard_at") or ""), reverse=True)

    async def panel_rows(self) -> list[dict]:
        if not self.running and self._loaded_at is not None and (
                self._clock() - self._loaded_at).total_seconds() > PANE_EVERY_S:
            self._rows_loaded = False     # another engine may be the one listening
            if self.book is not None:
                self.book.restart()
        await self._load_rows()
        if self.book is not None and not self.running:
            await self.book.load()
        return self.rows()

    def signal(self) -> Optional[dict]:
        """The newest signal of the last 24 hours."""
        best: Optional[dict] = None
        for r in self.rows():
            for st in r.get("steps") or []:
                d = st.get("data") or {}
                if st.get("name") == "decision" and d.get("signal") in ("buy", "sell"):
                    if best is None or str(st["at"]) > best["at"]:
                        best = {"side": d["signal"], "at": str(st["at"]), "price": d.get("price"), "late": d.get("late") is True,
                                "why": (r.get("verdict") or {}).get("gist") or r.get("headline")}
        return best

    def _last_case(self) -> Optional[dict]:
        """This run's newest case, else the newest saved one of the last 24 hours."""
        if self.case is not None:
            return self.case
        for r in self.rows():
            for st in r.get("steps") or []:
                if st.get("name") == "case" and (st.get("data") or {}).get("thesis"):
                    return {**st["data"], "at": str(st.get("at")), "item_id": r.get("id"),
                            "passed": st.get("ok") is True,
                            "about": (r.get("verdict") or {}).get("gist") or r.get("headline")}
        return None

    def _more(self) -> dict:
        if not self.cases:
            return {}
        s, left = self._s(), {}
        try:
            left = self._llm.btc_left()
        except Exception:                                         # noqa: BLE001
            pass
        clues = self._clues()
        up, down = ({c.voice for c in clues if c.direction == d} for d in ("up", "down"))
        last = self.price.last.price if self.price.live() else None
        return {"crowd": self.crowd.words() if self.crowd is not None else "",
                "accounts": list(s.x_handles),
                "background": {"text": s.background, "on": s.background_on,
                               "used": bool(s.background_at(self._clock()))}, "case": self._last_case(), "case_min": s.case_min,
                "alarm": self.alarm if self.alarm is not None and datetime.fromisoformat(
                    self.alarm["at"]) >= day_ago(self._clock()) else None,
                "clues": {"up": len(up), "down": len(down)},
                "posts": {"heard": self.heard_posts, "read": self.read_posts_n,
                          "waiting": len(self._posts), "why": self.posts_waiting,
                          "left": left.get("posts"), "daily": s.posts_daily},
                "cases": {"waiting": len(self._judge), "why": self.case_waiting,
                          "left": left.get("cases"), "daily": s.cases_daily},
                "book": None if self.book is None else self.book.public(last)}

    def health(self) -> dict:
        s = self._s()
        places = [{"key": k, "name": n, "fault": self.forums.faults.get(k),
                   "ok_at": self.forums.ok_at[k].isoformat() if k in self.forums.ok_at else None}
                  for k, n in PLACES.items()]
        for src, names in ((self.news, NEWSROOMS), (self.crowd, CROWD)):
            if self.cases and src is not None:
                places += [{"key": k, "name": x[0], "fault": src.faults.get(k),
                            "ok_at": src.ok_at[k].isoformat() if k in src.ok_at else None}
                           for k, x in names.items()]
        left = None
        try:
            left = self._llm.btc_calls_left()
        except Exception:                                         # noqa: BLE001
            pass
        return {"price": self.price.public(), "places": places, "waiting": self.waiting,
                "reads_left": left, "reads_daily": s.reads_daily, "check_s": s.check_s,
                "checked_at": self.checked_at.isoformat() if self.checked_at else None,
                **self._more(),
                "last_error": self.last_error, "history_read": self._rows_loaded, "signal": self.signal(),
                "rule": {"move_pct": s.move_pct, "volume_x": s.volume_x,
                         "confirm_min": s.confirm_min, "fresh_min": s.fresh_min}}


def build_btc(llm: Any, store: Any, settings: Callable[[], ListenSettings], *,
              trades: Any = None, alerts: Any = None) -> BtcListener:
    from app.path_a.listen.btc_book import BtcBook
    return BtcListener(price=BtcPrice(), forums=Forums(), llm=llm, store=store, settings=settings,
                       cases=True, alerts=alerts, news=Newsrooms(), crowd=Crowd(),
                       book=BtcBook(trades, lambda: settings().btc) if trades is not None else None)
