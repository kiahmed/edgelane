"""The Bitcoin listener (spec "Future listeners", FL-3; owner, 2026-12-31).

Always on the Listeners page, last in the row of tickers. It gives a BUY or a SELL on
Bitcoin when news with a clear direction is followed by Bitcoin's own price and volume.
A signal is a line on the page: no order, no paper trade, no alert to anyone.

What it hears
- the developers' forum and mailing list (``btc_forums``): the only things it reads
  itself, a short list picked without a model, then ONE model read each;
- what the market desk already read (its X accounts) and what the repo watch already
  read (GitHub), when that names Bitcoin. Those are handed over with the read already
  made: nothing is listened to twice and no model is asked twice. The desk reads inside
  the listening window only, so at night these come from the repo watch alone.

When it runs
- market hours (the listening window): always;
- outside them: only while its round-the-clock switch is on ("stop listening" on the
  page turns that off, and nothing else).

How a signal is made
1. ``filter``    where it came from and why it was picked;
2. ``verdict``   up or down for Bitcoin, and how much it matters (≥ ``min_materiality``);
                 news published more than ``fresh_min`` minutes before it was heard is
                 shown with its reading and ends here ("noted"): never a signal;
3. ``stock``     Bitcoin itself, watched for ``confirm_min`` minutes: the price moves
                 ≥ ``move_pct`` the same way since the news was heard AND volume is
                 ≥ ``volume_x`` times what is normal for that hour of the day;
4. ``decision``  BUY / SELL, or why not.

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

from app.path_a.listen import prompts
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
KEEP_ITEMS = 300
#: Names that ARE Bitcoin to a reader: the coin and the US funds that hold only it.
FUNDS = frozenset({"IBIT", "FBTC", "BITB", "ARKB", "GBTC", "BTC", "BITO", "HODL", "BTCO", "BRRR",
                   "BTC-USD", "BTCUSD"})
NAMES_IT = re.compile(r"\b(?:bitcoin|btc)\b", re.I)
CRYPTO = re.compile(r"\b(?:crypto\w*|digital assets?)\b", re.I)
#: … but not the companies around it: their news is not the coin's.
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
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    return round(min(1.0, max(lo, float(v))), 2)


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
                    tier="gemini", confidence=c or 0.0),
            " ".join(str(raw.get("why") or "").split())[:240])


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
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep):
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
        if ok and age > timedelta(minutes=s.fresh_min):
            mins = int(age.total_seconds() // 60)
            said = f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"
            self._finish(f, "noted", f"no signal: old news, published {said} before it was heard "
                         f"(at most {s.fresh_min} min counts)", ok=False, data={"age_min": mins})
        elif ok:
            heard = f.item.heard_at
            fresh = (now - heard).total_seconds() <= min(HANDOVER_S, s.confirm_min * 30)
            self._watched[f.id] = now if fresh else heard
        else:
            self._unsaved[f.id] = f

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
        """Newer news that passed its own reading says the opposite (old news read late
        does not count)."""
        other = "down" if f.direction == "up" else "up"
        return any(datetime.fromisoformat(r["heard_at"]) > f.item.heard_at
                   and r.get("direction") == other and r.get("outcome") != "noted"
                   and any(st.get("name") == "verdict" and st.get("ok")
                           for st in r.get("steps") or [])
                   for r in self.rows())

    def settle(self) -> None:
        """Every item being checked against Bitcoin's price and volume now."""
        s, now = self._s(), self._clock()
        waiting = [x for x in self.items.values() if x.outcome == "pending"]
        ids = {x.id for x in waiting}
        self._missed &= ids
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
                        and not late and not self._overtaken(f)):
                    said = (f"the price moved {r.move_pct:+.2f}% since it was heard, on "
                            f"{r.volume_x:.1f}x normal volume")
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
                    continue
            if late:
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
                self._finish(f, "unconfirmed", "no signal: newer news said the opposite"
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
                self.settle()
                self._trim()
            await self._sleep(TICK_S)

    async def _save_loop(self) -> None:
        """Apart from the settling: a slow database never delays a price check."""
        while True:
            if self._rows_loaded:
                await self.save()
            await self._sleep(TICK_S)

    async def run(self) -> None:
        """Until cancelled. When one part breaks, all stop and the service starts it
        again. What was still being checked at a stop is closed as that."""
        self.running = True
        self._rows_loaded = False         # another engine may have run it meanwhile
        stopped = False
        tasks = [asyncio.create_task(c, name=f"pa.listen.btc.{n}") for n, c in (
            ("price", self.price.run()), ("forums", self._forum_loop()),
            ("settle", self._settle_loop()), ("save", self._save_loop()))]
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
            for f in [x for x in self.items.values() if stopped and x.outcome == "pending"]:
                self._finish(f, "unconfirmed", "session ended — Bitcoin listening stopped before "
                             "the price check was finished", ok=False)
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
        await self._load_rows()
        return self.rows()

    def signal(self) -> Optional[dict]:
        """The newest signal of the last 24 hours."""
        best: Optional[dict] = None
        for r in self.rows():
            for st in r.get("steps") or []:
                d = st.get("data") or {}
                if st.get("name") == "decision" and d.get("signal") in ("buy", "sell"):
                    if best is None or str(st["at"]) > best["at"]:
                        best = {"side": d["signal"], "at": str(st["at"]), "price": d.get("price"),
                                "why": (r.get("verdict") or {}).get("gist") or r.get("headline")}
        return best

    def health(self) -> dict:
        s = self._s()
        places = [{"key": k, "name": n, "fault": self.forums.faults.get(k),
                   "ok_at": self.forums.ok_at[k].isoformat() if k in self.forums.ok_at else None}
                  for k, n in PLACES.items()]
        left = None
        try:
            left = self._llm.btc_calls_left()
        except Exception:                                         # noqa: BLE001
            pass
        return {"price": self.price.public(), "places": places, "waiting": self.waiting,
                "reads_left": left, "reads_daily": s.reads_daily, "check_s": s.check_s,
                "checked_at": self.checked_at.isoformat() if self.checked_at else None,
                "last_error": self.last_error, "history_read": self._rows_loaded, "signal": self.signal(),
                "rule": {"move_pct": s.move_pct, "volume_x": s.volume_x,
                         "confirm_min": s.confirm_min, "fresh_min": s.fresh_min}}


def build_btc(llm: Any, store: Any, settings: Callable[[], ListenSettings]) -> BtcListener:
    return BtcListener(price=BtcPrice(), forums=Forums(), llm=llm, store=store, settings=settings)
