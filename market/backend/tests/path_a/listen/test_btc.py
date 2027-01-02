"""The Bitcoin listener (spec FL-3): the price feed, the shortlist, what is heard once,
the signal rule, and when it runs. No network: exchanges, forums, model and database are
fakes; the messages have the exchanges' documented shapes."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.path_a.listen import btc as B
from app.path_a.listen import btc_forums as F
from app.path_a.listen import btc_price as P
from app.path_a.listen import llm as L
from app.path_a.listen.desk import Triage, TickerCall
from app.path_a.listen.models import BTC, DESK, FlowItem, RawItem, Step, flow_id, item_row
from app.path_a.listen.service import NOT_WATCHED
from app.path_a.listen.settings import DEFAULTS, BtcSettings, parse
from tests.path_a.listen.fakes_analyst import Clock, et
from tests.path_a.listen.test_batch7 import make_svc, tick
from tests.path_a.listen.test_llm import _gem, make, settings

NOW = datetime(2026, 12, 31, 3, 0, tzinfo=timezone.utc)      # 10 PM in New York
T0 = int(NOW.timestamp())


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------------ price --

def test_coinbase_messages():
    c = P.Coinbase()
    m = {"type": "match", "product_id": "BTC-USD", "price": "95000.5", "size": "0.25",
         "side": "sell", "time": iso(NOW), "trade_id": 1}
    assert c.trades(m) == [P.Trade(NOW, 95000.5, 0.25)]
    assert c.trades({**m, "type": "last_match"}) == []            # its volume is in the history
    assert c.trades({**m, "product_id": "ETH-USD"}) == [] and c.trades({**m, "price": "x"}) == []
    with pytest.raises(RuntimeError):
        c.trades({"type": "error", "message": "no"})
    got = c.history([[T0, 1, 4, 2, 3, 10], [T0 - 60, 1, 4, 2, 2.5, 9], ["bad"]])
    assert [(b.start, b.open, b.high, b.low, b.close, b.volume) for b in got] == [
        (T0 - 60, 2, 4, 1, 2.5, 9), (T0, 2, 4, 1, 3, 10)]
    assert c.history({"message": "NotFound"}) is None


def test_kraken_messages():
    k = P.Kraken()
    d = {"symbol": "BTC/USD", "side": "buy", "price": 95000.5, "qty": 0.25, "timestamp": iso(NOW)}
    assert k.trades({"channel": "trade", "type": "update", "data": [d]}) == [P.Trade(NOW, 95000.5, .25)]
    assert k.trades({"channel": "trade", "type": "snapshot", "data": [d]}) == []
    assert k.trades({"channel": "heartbeat"}) == []
    with pytest.raises(RuntimeError):
        k.trades({"method": "subscribe", "success": False, "error": "x"})
    row = [T0, "2", "4", "1", "3", "2.5", "10", 7]
    got = k.history({"error": [], "result": {"XXBTZUSD": [row], "last": 1}})
    assert (got[0].open, got[0].high, got[0].low, got[0].close, got[0].volume) == (2, 4, 1, 3, 10)
    assert k.history({"error": ["EGeneral"], "result": {}}) is None


def test_normal_volume_is_the_same_hour_of_other_days():
    hours = [P.Bar(T0 // 3600 * 3600 - 86400 * d + 3600 * h, 1, 1, 1, 1, 600.0 * (h + 1))
             for d in range(1, 8) for h in (0, 1)]
    hours.append(P.Bar(T0 // 3600 * 3600, 1, 1, 1, 1, 9e9))        # the running hour
    got = P.normal_volumes(hours, NOW)
    assert got == {3: 10.0, 4: 20.0}
    assert P.normal_volumes(hours[:6], NOW) == {}                 # three days: not enough


def price_at(clock, *, base=100.0, minutes=400, vol=10.0):
    p = P.BtcPrice(clock=clock, get=None)
    m0 = int(clock().timestamp()) // 60 * 60
    for i in range(minutes, -1, -1):
        p.bars[m0 - i * 60] = P.Bar(m0 - i * 60, base, base, base, base, vol)
    p.last, p.how = P.Trade(clock(), base, 0.0), "stream"
    p.normal = {h: 10.0 for h in range(24)}
    return p


def push(p, clock, minutes, price, vol, each=lambda: None):
    """Time passes; every new minute trades ``vol`` at ``price``."""
    for _ in range(minutes):
        clock.t += timedelta(minutes=1)
        p.add(P.Trade(clock(), price, vol))
        each()


def test_reading_measures_from_the_minute_before_the_news():
    clock = Clock(NOW)
    p = price_at(clock)
    push(p, clock, 3, 101.0, 30.0)
    r = p.reading(NOW, 5)
    assert (r.ref, r.price, r.move_pct) == (100.0, 101.0, 1.0)
    # the news minute (10) + three at 30, never the minutes before it
    assert r.minutes == 4 and r.volume_x == 2.5
    del p.bars[int(NOW.timestamp()) + 60]                         # a gap is not "no volume"
    assert p.reading(NOW, 5).volume_x is None
    clock.t += timedelta(seconds=P.STALE_S + 1)
    assert p.reading(NOW, 5) is None and p.public()["state"] == "down"


def test_reading_without_the_news_minute_is_unknown():
    p = price_at(Clock(NOW), minutes=5)
    assert p.reading(NOW - timedelta(hours=2), 5) is None


class WS:
    def __init__(self, frames):
        self.frames, self.sent, self.closed = list(frames), [], False

    async def send(self, m):
        self.sent.append(json.loads(m))

    async def recv(self):
        await asyncio.sleep(0)
        if not self.frames:
            raise ConnectionError("gone")
        return json.dumps(self.frames.pop(0))

    async def close(self):
        self.closed = True


async def test_the_backup_exchange_takes_over_and_never_mixes_volume():
    clock, mono = Clock(NOW), [0.0]
    used = []

    async def connect(url):
        used.append(url)
        if "coinbase" in url:
            raise ConnectionError("refused")
        return WS([{"channel": "trade", "type": "update", "data": [
            {"symbol": "BTC/USD", "price": 99.0, "qty": 1.0, "timestamp": iso(NOW)}]}])

    async def get(url):
        return None

    async def sleep(s):
        mono[0] += s
        if s >= P.POLL_S:
            await asyncio.sleep(3600)

    p = P.BtcPrice(clock=clock, connect=connect, get=get, monotonic=lambda: mono[0], sleep=sleep)
    p.bars[T0] = P.Bar(T0, 1, 1, 1, 1, 1)
    p.normal = {3: 5.0}
    t = asyncio.create_task(p.run())
    for _ in range(50):
        await asyncio.sleep(0)
        if p.last:
            break
    assert "coinbase" in used[0] and "kraken" in used[1]
    assert p.venue.name == "Kraken" and p.last.price == 99.0 and p.normal == {}
    assert p.bars[T0].volume == 1.0 and p.bars[T0].open == 99.0
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)


async def test_polling_dates_the_price_by_its_bar():
    clock = Clock(NOW)

    async def get(url):
        return [[T0 - 600, 90, 90, 90, 90, 5]] if "granularity=60" in url else None

    p = P.BtcPrice(clock=clock, get=get)
    assert await p.load_history(live_from_poll=True)
    assert p.last.price == 90 and not p.live()                    # ten minutes old: not live


# ----------------------------------------------------------------- forums --

def topic(i, title, *, hours=2.0, views=10, likes=0, cat=8, user=1, posts=1):
    return {"id": i, "title": title, "created_at": iso(NOW - timedelta(hours=hours)),
            "last_posted_at": iso(NOW - timedelta(hours=1)), "views": views, "posts_count": posts,
            "op_like_count": likes, "category_id": cat,
            "posters": [{"description": "Original Poster, Most Recent Poster", "user_id": user}]}


USERS = {1: {"id": 1, "username": "dev", "trust_level": 2},
         2: {"id": 2, "username": "new", "trust_level": 0}}


def test_the_shortlist():
    big = F.names_of_big([topic(9, "Waystone: great bitcoin protocol", views=9000),
                          topic(8, "Something small about Covenants", views=50)])
    assert big == {"waystone": 9}
    # a hot name is in many titles: it still counts
    hot = [topic(100 + i, f"Waystone part {i}") for i in range(7)] + [
        topic(200 + i, "Something else") for i in range(100)]
    assert "waystone" in F.names_of_big([topic(9, "Waystone: bitcoin upgrade", views=9000), *hot])
    pick = lambda t: F.pick_topic(t, USERS, big, NOW)[0]          # noqa: E731
    assert "Waystone" in pick(topic(1, "Breaking Waystone"))
    assert pick(topic(1, "Breaking Waystone", user=2)) is None    # no standing, no likes
    assert pick(topic(9, "Waystone: great bitcoin protocol")) is None   # the thread itself
    assert pick(topic(1, "Other", views=250)).startswith("read fast")
    assert pick(topic(1, "Other", views=20, hours=0.05)) is None  # a handful of views is not fast
    assert "12 likes" in pick(topic(1, "Other", likes=12, user=2))
    assert pick(topic(1, "Other", likes=12, cat=5)) is None and pick(topic(1, "Other")) is None


def post(n, user, text):
    return {"post_number": n, "username": user, "cooked": f"<p>{text}</p>",
            "created_at": iso(NOW - timedelta(minutes=60 - n))}


def test_only_the_authors_words_are_read():
    data = {"post_stream": {"posts": [post(1, "dev", "First &amp; main"), post(2, "x", "reply"),
                                      post(3, "dev", "I was wrong")]}}
    th = F.topic_thread(topic(5, "T"), data, "why", {})
    assert "First & main" in th.text and "I was wrong" in th.text and "reply" not in th.text
    assert th.key == "5:3"
    data["post_stream"]["posts"].pop()
    assert F.topic_thread(topic(5, "T"), data, "why", {}).key == "5"
    assert F.topic_thread(topic(5, "T"), {}, "why", {}) is None


def atom(rows):
    e = "".join(f"<entry><author><name>{a}</name><email>x@y.z</email></author><title>{t}</title>"
                f"<updated>{iso(at)}</updated><link href='https://gnusha.org/{i}'/>"
                f"<content type='xhtml'><div xmlns='http://www.w3.org/1999/xhtml'><pre>{b}</pre>"
                "</div></content></entry>" for i, (a, t, at, b) in enumerate(rows))
    return f"<feed xmlns='http://www.w3.org/2005/Atom'>{e}</feed>".encode()


def test_the_mailing_list():
    h = timedelta(hours=1)
    rows = F.parse_feed(atom([
        ("Ann", "[bitcoindev] [BIP Proposal] A thing", NOW - h, "text"),
        ("Bob", "Re: [bitcoindev] [BIP Proposal] A thing", NOW, "> quoted\nanswer"),
        ("Cat", "[bitcoindev] Quiet", NOW - h, "text"),
        ("Dan", "[bitcoindev] Same on forum", NOW - h, "text")]))
    assert "x@y.z" not in json.dumps(rows, default=str) and rows[1]["text"] == "answer"
    got = F.pick_mail(rows, ["Same on Forum"], NOW)
    assert [(t.title, t.why) for t in got] == [
        ("[BIP Proposal] A thing", "a proposal"), ("Same on forum", "also picked on the forum")]
    busy = [("Eve", "Re: Old", NOW - timedelta(minutes=i), "a") for i in range(4)]
    assert F.pick_mail(F.parse_feed(atom(busy)), [], NOW)[0].why == "3 answers within the hour"
    assert F.parse_feed(b"<html/>") is None and F.parse_feed(b"junk") is None


async def test_a_thread_is_fetched_again_only_when_something_was_added():
    t = topic(5, "Other", views=900)
    asked = []

    async def get(url):
        asked.append(url)
        if url.endswith("/latest.json"):
            return 200, json.dumps({"users": list(USERS.values()),
                                    "topic_list": {"topics": [t]}}).encode()
        if "&page=" in url:
            return 200, json.dumps({"topic_list": {"topics": []}}).encode()
        if "/t/5.json" in url:
            return 200, json.dumps({"post_stream": {"posts": [post(1, "dev", "hello")]}}).encode()
        return 503, None

    f = F.Forums(get=get, clock=lambda: NOW)
    assert [x.key for x in await f.check(24)] == ["5"]
    await f.check(24)
    assert sum("/t/5.json" in u for u in asked) == 1
    assert f.faults == {"bitcoindev": "It answered HTTP 503."}
    t["last_posted_at"] = iso(NOW)
    await f.check(24)
    assert sum("/t/5.json" in u for u in asked) == 2


# --------------------------------------------------------------- listener --

class Store:
    def __init__(self, rows=(), ids=()):
        self.rows_, self.ids, self.saved, self.fail = list(rows), set(ids), [], False

    down = False

    async def items(self, *, ticker, since_day, limit):
        assert ticker == BTC
        return None if self.down else list(self.rows_)

    async def item_known(self, i):
        return None if self.down else i in self.ids

    async def save_item(self, f):
        if self.fail or self.down:
            return False
        self.saved.append(f)
        self.ids.add(f.id)
        self.rows_ = [x for x in self.rows_ if x["id"] != f.id] + [item_row(f)]
        return True


ANSWER = {"about_bitcoin": True, "is_new": True, "direction": "up", "sentiment": 0.7,
          "materiality": 0.8, "confidence": 0.7, "gist": "a feared risk is gone", "why": "relief"}


class Model:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers) or [ANSWER], 0

    known = True

    def btc_calls_left(self):
        return 9 if self.known else None

    async def btc_ready(self):
        return self.known

    async def btc_json(self, system, user, schema):
        self.calls += 1
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return (None, "m", a, 0.0) if isinstance(a, str) else (a, "m", None, 0.01)


class Threads:
    faults: dict = {}
    ok_at: dict = {}

    def __init__(self, *t):
        self.t = list(t)

    async def check(self, max_age_h):
        return self.t


def thread(key="5"):
    return F.Thread("delving", key, "A title", "https://delvingbitcoin.org/t/5", "dev", NOW,
                    "words", "read fast", {"views": 900})


def listener(clock, *, threads=(), model=None, store=None):
    b = B.BtcListener(price=price_at(clock), forums=Threads(*threads), llm=model or Model(),
                      store=store or Store(), settings=lambda: DEFAULTS, clock=clock)
    b.running = True
    return b


def signal_of(b):
    return (b.signal() or {}).get("side")


async def test_news_then_price_and_volume_is_a_buy():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread()])
    await b.check_forums()
    b.settle()
    assert [f.outcome for f in b.items.values()] == ["pending"] and signal_of(b) is None
    push(b.price, clock, 3, 100.6, 30.0)
    b.settle()
    await b.save()
    f = b._store.saved[0]
    assert f.outcome == "would_trade" and signal_of(b) == "buy" and f.ticker == BTC
    assert [s.name for s in f.steps] == ["filter", "verdict", "stock", "decision"]
    assert f.cost_usd == pytest.approx(0.01)
    await b.check_forums()
    assert b._llm.calls == 1                                      # read once


async def test_down_news_is_a_sell_and_each_half_alone_is_nothing():
    clock = Clock(NOW)
    down = {**ANSWER, "direction": "down"}
    for price, vol, want in ((99.0, 30.0, "sell"), (99.0, 5.0, None), (99.9, 30.0, None),
                             (101.0, 30.0, None)):
        clock.t = NOW
        b = listener(clock, threads=[thread()], model=Model(down))
        await b.check_forums()
        push(b.price, clock, 5, price, vol, b.settle)
        assert signal_of(b) == want, (price, vol)
    push(b.price, clock, 60, 101.0, 30.0, b.settle)
    b.settle()
    assert next(iter(b.items.values())).outcome == "unconfirmed"


async def test_no_live_price_is_a_fault_never_a_signal():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread()])
    await b.check_forums()
    clock.t += timedelta(minutes=61)
    b.settle()
    f = next(iter(b.items.values()))
    assert f.outcome == "error" and "could not be read" in f.steps[-1].reason


async def test_unknown_normal_volume_gives_no_signal():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread()])
    b.price.normal = {}
    await b.check_forums()
    push(b.price, clock, 5, 105.0, 900.0)
    b.settle()
    assert signal_of(b) is None


async def test_the_same_side_twice_is_one_signal_also_after_a_restart():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread("5"), thread("6")])
    await b.check_forums()
    push(b.price, clock, 3, 100.6, 30.0)
    b.settle()
    await b.save()
    assert sorted(f.outcome for f in b._store.saved) == ["repeat", "would_trade"]
    rows = [item_row(f) for f in b._store.saved]
    b2 = listener(clock, threads=[thread("5"), thread("7")], store=Store(rows))
    await b2._load_rows()
    await b2.check_forums()
    assert b2._llm.calls == 1                                     # "5" is known
    push(b2.price, clock, 3, 102.0, 30.0)
    b2.settle()
    assert [f.outcome for f in b2.items.values()] == ["repeat"]


async def test_model_trouble():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread("5"), thread("6")], model=Model(L.BTC_SPENT))
    await b.check_forums()
    assert b._llm.calls == 1 and not b.items and "used up" in b.waiting   # held, not a try
    b = listener(clock, threads=[thread()], model=Model("gemini error: x"))
    for _ in range(B.MAX_TRIES):
        await b.check_forums()
    assert next(iter(b.items.values())).outcome == "error"
    b = listener(clock, threads=[thread()], model=Model({**ANSWER, "direction": "none"}))
    await b.check_forums()
    assert next(iter(b.items.values())).outcome == "weak"
    assert B.parse_read({**ANSWER, "materiality": "high"}, "m") is None
    assert B.parse_read({**ANSWER, "direction": "buy"}, "m") is None


def desk_item():
    raw = RawItem("x", "p1", "Strategic reserve", NOW, author="whitehouse", url="https://x.com/1")
    return FlowItem(flow_id(DESK, "x", "p1"), DESK, NOW.date(), raw)


def tri(sectors=(), tickers=(), m=0.8):
    return Triage(True, False, "up", m, "gist", list(sectors), list(tickers), model="d")


async def test_the_desk_and_the_repo_watch_are_heard_once_without_a_second_read():
    clock = Clock(NOW)
    b = listener(clock)
    b.on_desk(desk_item(), tri([{"name": "chips", "direction": "up"}]))
    assert not b.items                                            # not about Bitcoin
    b.on_desk(desk_item(), tri([{"name": "bitcoin", "direction": "down"}]))
    b.on_desk(desk_item(), tri([{"name": "bitcoin", "direction": "down"}]))
    f, = b.items.values()
    assert f.id == flow_id(BTC, "x", "p1") and f.direction == "down" and b._llm.calls == 0
    raw = RawItem("github", "org/r", "New repository", NOW, author="org")
    st = lambda **kw: Step("verdict", True, "why", NOW, data={               # noqa: E731
        "asset": "bitcoin", "stance": "bullish", "materiality": 0.6, "what": "w", **kw})
    repo = FlowItem("i", DESK, NOW.date(), raw, steps=[st(asset="zcash", materiality=0.9)])
    b.on_repo(repo)
    assert len(b.items) == 1
    repo.steps.append(st())
    b.on_repo(repo)
    assert len(b.items) == 2 and repo.outcome == "pending"        # the repo item is untouched
    b.running = False
    b.on_desk(replace(desk_item(), item=replace(raw, platform="x", item_key="p2")),
              tri([{"name": "bitcoin", "direction": "up"}]))
    assert len(b.items) == 2                                      # stopped: hears nothing


def test_desk_read_prefers_the_named_fund():
    t = tri([{"name": "crypto", "direction": "down"}], [TickerCall("IBIT", "up", .9, "w")])
    assert B.desk_read(t)[0] == "up"
    assert B.desk_read(tri([{"name": "ethereum", "direction": "up"}])) is None
    assert B.desk_read(tri([{"name": "digital assets", "direction": "up"}]))[0] == "up"


async def test_a_stop_closes_what_was_being_checked():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread()])
    async def forever():
        await asyncio.sleep(3600)
    b.price.run = forever
    t = asyncio.create_task(b.run())
    for _ in range(20):
        await asyncio.sleep(0)
    assert b.running and len(b.items) == 1
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    f, = b._store.saved
    assert not b.running and f.outcome == "unconfirmed" and f.steps[-1].reason.startswith("session ended")


# ------------------------------------------------- allowance and settings --

async def test_its_own_allowance_outside_the_window():
    s = replace(settings(), btc=BtcSettings(reads_daily=2))
    llm, post, _ = make([], gemini=_gem(ANSWER), s=s)
    llm._window_open = lambda: False
    d, _, err, _ = await llm.btc_json("sys", "user", B.SCHEMA)
    assert d == ANSWER and err is None and not post.bodies and llm.btc_calls_left() == 1
    _, err, _ = await llm.free_json("NVDA", "sys", "user", stage="listen_source_map")
    assert err == L.CLOSED                                        # the door closes behind it
    await llm.btc_json("sys", "user", B.SCHEMA)
    assert (await llm.btc_json("sys", "user", B.SCHEMA))[2] == L.BTC_SPENT
    assert llm.repo_calls_left() == s.repos.reads_daily           # nobody else's allowance
    llm, *_ = make([], gemini=None, s=s)
    assert (await llm.btc_json("sys", "user", B.SCHEMA))[2] == "no llm"
    assert llm.btc_calls_left() == 2                              # not sent: not used up


def test_settings():
    s, w = parse({"enabled": True, "btc": {"move_pct": 1, "check_s": 5, "nope": 1, "confirm_min": 30}})
    assert (s.btc.move_pct, s.btc.check_s, s.btc.confirm_min) == (1.0, 60, 30) and len(w) == 2
    assert not parse({"btc": "x"})[0].btc.enabled and not parse({"btc": {"enabled": 1}})[0].btc.enabled


# ---------------------------------------------------------------- service --

class Part:
    running = False

    def __init__(self):
        self.runs = self.stops = 0

    async def run(self):
        self.runs += 1
        self.running = True
        try:
            await asyncio.sleep(3600)
        finally:
            self.stops += 1
            self.running = False

    def health(self):
        return {"price": {"state": "up", "price": 1.0, "detail": ""}}

    async def panel_rows(self):
        return []


def btc_svc(clock, switch=True):
    svc, state, analysts, lst = make_svc(clock)
    box = SimpleNamespace(on=switch, ok=True)

    async def read():
        return box.on

    async def write(on):
        if box.ok:
            box.on = on
        return box.ok
    svc.store.btc_round_the_clock, svc.store.set_btc_round_the_clock = read, write
    svc.parts.btc = Part()
    return svc, state, box


async def test_stop_ends_the_night_and_never_market_hours():
    clock = Clock(et(2026, 12, 22, 20, 0))
    svc, state, box = btc_svc(clock)
    b = svc.parts.btc
    await svc.step(); await tick()
    assert b.running and not svc.active                           # night: on by default
    assert await svc.set_btc_all_hours(False)
    assert not b.running and svc.btc_block()["price"]["state"] == "off"
    clock.t = et(2026, 12, 23, 10, 0)
    await svc.step(); await tick()
    assert b.running and svc.active                               # market hours: always
    clock.t = et(2026, 12, 23, 16, 1)
    await svc.step(); await tick()
    assert not b.running
    assert await svc.set_btc_all_hours(True)
    await tick()
    assert b.running
    state.held = False
    await svc.step()
    assert not b.running
    await svc.shutdown()


async def test_on_it_runs_through_the_close_without_a_break():
    clock = Clock(et(2026, 12, 22, 15, 59))
    svc, _, _ = btc_svc(clock)
    await svc.step(); await tick()
    clock.t = et(2026, 12, 22, 16, 1)
    await svc.step(); await tick()
    assert not svc.active and svc.parts.btc.running and svc.parts.btc.runs == 1
    await svc.shutdown()


async def test_an_unread_switch_is_market_hours_only_and_said():
    svc, _, box = btc_svc(Clock(et(2026, 12, 22, 20, 0)), switch=None)
    await svc.step(); await tick()
    assert not svc.parts.btc.running and "could not be read" in svc.btc_block()["fault"]
    box.ok = False
    assert not await svc.set_btc_all_hours(True)


async def test_the_panel_and_the_watch_list():
    svc, *_ = btc_svc(Clock(et(2026, 12, 22, 20, 0)))
    d = await svc.ticker_detail("btc-usd")
    assert d["ticker"] == BTC and d["btc"]["company"] == "Bitcoin" and d["items"] == []
    assert BTC not in svc.snapshot()["tickers"] and svc.snapshot()["btc"]["ticker"] == BTC
    assert BTC in NOT_WATCHED


def test_routes(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.path_a.listen import api as A
    svc = SimpleNamespace(sent=[])

    async def switch(on):
        svc.sent.append(on)
        return on
    svc.set_btc_all_hours = switch
    app = FastAPI()
    app.include_router(A.build_router(get_service=lambda r: svc))
    app.dependency_overrides[A.require_listen_admin] = lambda: {}
    app.dependency_overrides[A.get_current_user] = lambda: {}
    c = TestClient(app)
    assert c.post(f"{A.PREFIX}/btc", json={"round_the_clock": True}).status_code == 200
    assert c.post(f"{A.PREFIX}/btc", json={"round_the_clock": False}).status_code == 503
    assert c.post(f"{A.PREFIX}/exclude", json={"ticker": BTC, "excluded": True}).status_code == 422
    assert c.post(f"{A.PREFIX}/sources", json={"ticker": BTC, "platform": "x",
                                               "handle": "a"}).status_code == 422
    assert c.post(f"{A.PREFIX}/sources", json={"ticker": "NVDA", "platform": "delving",
                                               "handle": "a"}).status_code == 422


async def test_the_switch_row():
    from app.path_a.listen.store import ListenStore
    box = SimpleNamespace(rows=[], wrote=None)

    class C:
        async def select_many(self, *a, **k):
            if box.rows == "fail":
                raise RuntimeError
            return box.rows

        async def upsert_row(self, table, row, key):
            box.wrote = row
            return True
    s = ListenStore(C())
    assert await s.btc_round_the_clock() is True                  # never set: on
    for rows, want in (([{"settings": {"round_the_clock": False}}], False),
                       ([{"settings": '{"round_the_clock": true}'}], True),
                       ([{"settings": {"round_the_clock": "no"}}], None), ("fail", None)):
        box.rows = rows
        assert await s.btc_round_the_clock() is want
    assert await s.set_btc_round_the_clock(False)
    assert box.wrote == {"section": "path_a_listen_btc", "settings": {"round_the_clock": False}}


def test_the_whole_thing_is_wired():
    from app.path_a.listen.service import build_listen
    app = SimpleNamespace(gemini_api_key="k", gemini_model="m")
    svc = build_listen(app, None, may_act=lambda: False, supabase=SimpleNamespace())
    b = svc.parts.btc
    assert b is not None and svc.parts.repos.on_saved == b.on_repo
    assert svc.parts.desk.d.on_read == b.on_desk


# ------------------------------------------------ what the review found --

def test_customers_never_see_bitcoin():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.path_a.listen import public_api as A
    app = FastAPI()
    app.include_router(A.build_router(get_service=lambda r: None, get_store=lambda r: None))
    app.dependency_overrides[A.require_news_access] = lambda: {}
    c = TestClient(app)
    for sym in ("BTC-USD", "btc-usd"):
        assert c.get(A.PATH.replace("{symbol}", sym)).status_code == 422
    assert c.get(A.PATH.replace("{symbol}", "NVDA")).status_code == 503   # past the gate: no store here


def reply(n, text="Thanks!", at=None):
    t = thread(f"5:{n}")
    return replace(t, first_text="words", first_at=NOW, later=[(n, text, at or NOW + timedelta(hours=2))],
                   published_at=at or NOW + timedelta(hours=2))


async def test_a_reply_is_judged_alone_and_never_repeats_the_threads_signal():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread("5")])
    await b.check_forums()
    push(b.price, clock, 3, 100.6, 30.0)
    b.settle()
    asked = []
    real = b._llm.btc_json

    async def spy(system, user, schema):
        asked.append(user)
        return await real(system, user, schema)
    b._llm.btc_json = spy
    push(b.price, clock, 120, 100.6, 10.0)
    b.forums.t = [reply(9), thread("6")]
    await b.check_forums()
    assert "ALREADY public" not in asked[0]                         # a new thread goes first
    assert "ALREADY public" in asked[1] and "Thanks!" in asked[1].split("NEW, written")[1]
    push(b.price, clock, 3, 102.0, 30.0)
    b.items = {k: v for k, v in b.items.items() if v.item.item_key != "6"}
    b.settle()
    assert [f.outcome for f in b.items.values()] == ["would_trade", "repeat"]
    for n in (10, 11, 12):
        b.forums.t = [reply(n)]
        await b.check_forums()
    assert len(asked) == 4                                        # a chatty author is cut off


async def test_a_failed_read_after_a_restart_repeats_and_overwrites_nothing():
    clock, s = Clock(NOW), Store()
    b = listener(clock, threads=[thread()], store=s)
    await b.check_forums()
    push(b.price, clock, 3, 101.0, 30.0)
    b.settle()
    await b.save()
    first = dict(s.rows_[0])
    clock.t += timedelta(hours=2)
    s.down = True
    b2 = listener(clock, threads=[thread()], store=s)
    await b2.check_forums()
    assert b2._llm.calls == 0 and b2.waiting and "could not be read" in b2.last_error
    assert await b2.panel_rows() == [] and b2.health()["history_read"] is False
    s.down = False
    await b2.check_forums()
    b2.settle()
    await b2.save()
    assert b2._llm.calls == 0 and b2.last_error is None and s.rows_ == [first]


async def test_a_check_that_was_held_up_is_not_called_no_follow_through():
    clock, s = Clock(NOW), Store()
    b = listener(clock, threads=[thread()], store=s)
    await b.check_forums()
    b.settle()
    push(b.price, clock, 61, 101.0, 30.0)                         # nothing settled in between
    b.settle()
    f, = b.items.values()
    assert f.outcome == "error" and "watched the whole time" in f.steps[-2].reason


async def test_a_dead_database_never_holds_up_a_stop():
    clock, n = Clock(NOW), []

    class Slow(Store):
        async def save_item(self, f):
            n.append(f.id)
            await asyncio.sleep(3600)
    b = listener(clock, threads=[thread(str(i)) for i in range(8)], store=Slow())

    async def forever():
        await asyncio.sleep(3600)
    b.price.run = forever
    old, B.STOP_SAVE_S = B.STOP_SAVE_S, 0.05
    try:
        t = asyncio.create_task(b.run())
        for _ in range(40):
            await asyncio.sleep(0)
        t.cancel()
        await asyncio.wait_for(asyncio.gather(t, return_exceptions=True), 2)
    finally:
        B.STOP_SAVE_S = old
    assert len(n) == 1 and len(b._unsaved) == 8                   # kept for the next start


async def test_one_unsavable_item_does_not_block_the_others():
    clock = Clock(NOW)

    class Picky(Store):
        async def save_item(self, f):
            return f.item.item_key != "1" and await super().save_item(f)
    b = listener(clock, threads=[thread("1"), thread("2")], store=Picky(),
                 model=Model({**ANSWER, "direction": "none"}))
    await b.check_forums()
    await b.save()
    assert not b._store.saved and b.last_error
    await b.save()
    assert [f.item.item_key for f in b._store.saved] == ["2"]


def test_price_trouble_is_said():
    p = price_at(Clock(NOW))
    assert p.public()["problem"] is None
    p.how = "polling"
    assert "do not answer" in p.public()["problem"]
    p.normal, p.normal_tried = {4: 1.0}, True                     # only THIS hour is missing
    assert "no signal" in p.public()["problem"]


def test_the_24_hour_figures_need_24_hours():
    p = price_at(Clock(NOW))
    assert p.day_change() == (None, None)
    p.hours = [P.Bar(T0 - 3600 * i, 80, 80, 80, 80, 600.0) for i in range(1, 30)]
    assert p.day_change() == (25.0, 14400.0)
    del p.hours[5]
    assert p.day_change() == (25.0, None)


async def test_the_page_never_keeps_the_opposite_side():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread("1")])
    await b.check_forums()
    push(b.price, clock, 3, 101.0, 30.0)
    b.settle()
    for key, side, price in (("2", "down", 99.0), ("3", "up", 101.0)):
        push(b.price, clock, 6, b.price.last.price, 10.0, b.settle)
        b.forums.t, b._llm.answers = [thread(key)], [{**ANSWER, "direction": side}]
        await b.check_forums()
        push(b.price, clock, 3, price, 40.0)
        b.settle()
        assert signal_of(b) == {"down": "sell", "up": "buy"}[side]


async def test_a_dead_first_exchange_does_not_wipe_the_second():
    clock = Clock(NOW)
    p = P.BtcPrice(clock=clock)
    bars = {"error": [], "result": {"X": [[T0 - 60 * i, "9", "9", "9", "9", "9", "5", 1]
                                          for i in range(3)]}}
    urls = []

    async def get(url):
        urls.append(url)
        if "kraken" in url:
            return bars
        assert p.last is None or p.venue.name == "Kraken"         # nothing dropped meanwhile
        return None
    n = [0.0]

    async def sleep(s):
        n[0] += s
    p._get, p._sleep, p._mono = get, sleep, lambda: n[0]
    await p._poll()
    assert p.venue.name == "Kraken" and p.last.price == 9 and p.how == "polling"
    assert sum("coinbase" in u for u in urls) == 1                # the one that answers goes first


def test_the_desk_must_be_as_sure_as_for_a_stock():
    assert B.desk_read(tri([], [TickerCall("IBIT", "up", .05, "w")])) is None
    assert B.desk_read(tri([{"name": "crypto miners", "direction": "up"}])) is None
    assert B.desk_read(tri([{"name": "crypto", "direction": "up"}], m=0.5)) is None
    assert B.desk_read(tri([], [TickerCall("BTC-USD", "down", .9, "w")]))[0] == "down"


async def test_a_missing_list_of_big_threads_is_said():
    async def get(url):
        if url.endswith("/latest.json"):
            return 200, json.dumps({"users": [], "topic_list": {"topics": []}}).encode()
        return 503, None
    f = F.Forums(get=get, clock=lambda: NOW)
    await f.check(24)
    assert "big threads" in f.faults["delving"]


# ------------------------------------------- what the second review found --

async def test_a_selloff_never_confirms_older_good_news():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread("1")])
    await b.check_forums()
    push(b.price, clock, 40, 102.0, 5.0, b.settle)                # up, but on thin volume
    b.forums.t, b._llm.answers = [thread("2")], [{**ANSWER, "direction": "down"}]
    push(b.price, clock, 1, 101.6, 60.0, b.settle)                # selling, before the news is read
    assert signal_of(b) is None
    await b.check_forums()
    for p in (101.4, 101.1, 100.8, 100.7, 100.6):
        push(b.price, clock, 1, p, 60.0, b.settle)
        assert signal_of(b) != "buy"
    assert signal_of(b) == "sell"
    push(b.price, clock, 4, 102.5, 60.0, b.settle)                # overtaken: stays silent
    assert signal_of(b) == "sell"
    push(b.price, clock, 20, 102.5, 10.0, b.settle)
    assert next(f for f in b.items.values() if f.item.item_key == "1"
                ).steps[-1].reason.endswith("newer news said the opposite")


async def test_a_thread_may_repeat_its_side_after_the_opposite():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread("5")])
    for t, side, price in ((thread("5"), "up", 101.0), (thread("6"), "down", 99.0),
                           (reply(9, "It works after all"), "up", 101.0)):
        b.forums.t, b._llm.answers = [t], [{**ANSWER, "direction": side}]
        push(b.price, clock, 7, b.price.last.price, 10.0, b.settle)
        await b.check_forums()
        push(b.price, clock, 3, price, 40.0, b.settle)
        assert signal_of(b) == {"up": "buy", "down": "sell"}[side]


@pytest.mark.parametrize("what", ["late", "feed", "normal"])
async def test_what_was_never_checked_is_not_a_failed_signal(what):
    clock = Clock(NOW)
    b = listener(clock)
    raw = RawItem("github", "org/r", "New repository", NOW, author="org")
    f = FlowItem("i", DESK, NOW.date(), raw, steps=[Step("verdict", True, "why", NOW, data={
        "asset": "bitcoin", "stance": "bullish", "materiality": 0.8, "what": "w"})])
    if what == "late":                                            # handed over 61 minutes on
        push(b.price, clock, 61, 100.0, 10.0)
        b.on_repo(f)
        b.settle()
    else:
        b.on_repo(f)
        b.settle()
        if what == "normal":
            b.price.normal = {}
        else:
            clock.t += timedelta(minutes=50)
            b.settle()                                            # no live price
        push(b.price, clock, 61, 100.0, 10.0, b.settle)
    got, = b.items.values()
    assert got.outcome == "error" and "could not be watched" in got.steps[-2].reason


async def test_a_short_restart_does_not_spoil_a_check():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread()])
    await b.check_forums()
    push(b.price, clock, 10, 100.0, 10.0, b.settle)
    clock.t += timedelta(seconds=5)
    b._rows_loaded = False
    await b._load_rows()
    push(b.price, clock, 55, 100.0, 10.0, b.settle)
    assert next(iter(b.items.values())).outcome == "unconfirmed"


async def test_a_thread_with_no_price_check_still_counts_as_read():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread("5")])
    await b.check_forums()
    clock.t += timedelta(minutes=61)
    b.settle()
    assert next(iter(b.items.values())).outcome == "error"
    assert b._read_before(reply(9)) == [1]


async def test_an_unfinished_hour_is_not_counted():
    p = price_at(Clock(NOW))

    async def get(url):
        return [[T0 - 3600 * i, 80, 80, 80, 80, 600.0 if i else 10.0] for i in range(30)]
    p._get = get
    await p.load_history()
    assert max(b.start for b in p.hours) == T0 - 3600 and p.day_change()[1] == 14400.0


async def test_saved_opposite_news_still_silences_the_older_item():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread("1")])
    await b.check_forums()
    push(b.price, clock, 6, 100.0, 10.0, b.settle)
    b.forums.t, b._llm.answers = [thread("2")], [{**ANSWER, "direction": "down"}]
    await b.check_forums()
    push(b.price, clock, 3, 99.0, 40.0, b.settle)
    await b.save()
    b._rows_loaded = False                                        # one part broke and restarted
    await b._load_rows()
    push(b.price, clock, 5, 101.5, 60.0, b.settle)
    assert signal_of(b) == "sell"


# ------------------------------------------------ old news (the owner's reviewer) --

@pytest.mark.parametrize("age_min,want", [(18 * 60, None), (61, None), (60, "buy"), (5, "buy")])
async def test_old_news_is_shown_and_never_signals(age_min, want):
    clock = Clock(NOW)
    t = replace(thread(), published_at=NOW - timedelta(minutes=age_min))
    b = listener(clock, threads=[t])
    await b.check_forums()
    push(b.price, clock, 5, 101.0, 30.0, b.settle)
    await b.save()
    f, = b._store.saved
    assert signal_of(b) == want and f.outcome == ("would_trade" if want else "noted")
    if not want:
        assert f.direction == "up" and "old news, published" in f.steps[-1].reason
        assert not any(s.name == "stock" for s in f.steps)


async def test_a_fresh_word_in_an_old_thread_is_judged_alone():
    clock = Clock(NOW)
    at = NOW - timedelta(minutes=5)
    t = replace(reply(9, "Thanks!", at), first_at=NOW - timedelta(hours=20))
    b = listener(clock, threads=[t])
    asked = []
    real = b._llm.btc_json

    async def spy(system, user, schema):
        asked.append(user)
        return await real(system, user, schema)
    b._llm.btc_json = spy
    await b.check_forums()
    old, new = asked[0].split("NEW, written")
    assert "words" in old and "Thanks!" not in old and "Thanks!" in new
    assert t.old_to(NOW - timedelta(minutes=1)) is None           # all old: read as a whole
    assert replace(t, first_at=at).old_to(NOW - timedelta(hours=1)) is None


async def test_old_opposite_news_does_not_silence_fresh_news():
    clock = Clock(NOW)
    b = listener(clock, threads=[thread("1")])
    await b.check_forums()
    push(b.price, clock, 1, 100.0, 10.0, b.settle)
    b.forums.t = [replace(thread("2"), published_at=NOW - timedelta(hours=9))]
    b._llm.answers = [{**ANSWER, "direction": "down"}]
    await b.check_forums()
    push(b.price, clock, 3, 101.0, 40.0, b.settle)
    assert signal_of(b) == "buy"


def test_answers_do_not_make_an_old_mail_new():
    rows = [("Eve", "[bitcoindev] Old", NOW - timedelta(hours=20), "the news")] + [
        ("X", "Re: [bitcoindev] Old", NOW - timedelta(minutes=i), "a") for i in range(4)]
    t, = F.pick_mail(F.parse_feed(atom(rows)), [], NOW)
    assert t.published_at == NOW - timedelta(hours=20) and t.active_at == NOW
