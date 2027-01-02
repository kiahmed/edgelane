"""Bitcoin, part 2 (spec FL-3; owner, 2027-01-01): many ears round the clock, a case built
from several sources before the price is asked, and someone is told. No network."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.path_a.listen import btc as B
from app.path_a.listen import btc_case as C
from app.path_a.listen import btc_feeds as E
from app.path_a.listen import llm as L
from app.path_a.listen.btc_alerts import BtcAlerts
from app.path_a.listen.btc_book import ACCOUNT, BtcBook
from app.path_a.listen.desk import Triage
from app.path_a.listen.listeners.alpaca_news import parse_news
from app.path_a.listen.listeners.x_stream import XStreamListener
from app.path_a.listen.models import BTC, FlowItem, RawItem, Targets, flow_id
from app.path_a.research import PageTime
from app.path_a.listen.settings import DEFAULTS, BtcSettings, parse
from tests.path_a.listen.fakes_analyst import Clock, et
from tests.path_a.listen.test_batch7 import tick
from tests.path_a.listen.test_btc import NOW, Store, Threads, btc_svc, price_at, push, signal_of
from tests.path_a.listen.test_read_counts import Saved, engine

POST = {"about_bitcoin": True, "is_new": True, "direction": "down", "sentiment": -0.7,
        "materiality": 0.7, "confidence": 0.7, "gist": "an exchange halts withdrawals", "why": "fear"}
URL = "https://news.example/a"


def case(**k):
    return {"direction": "down", "conviction": 0.8, "already_priced": False, "expected_move_pct": 4, "reasons": 2, "thesis": "money leaves",
            "wrong_if": "withdrawals open again", "evidence": [
                {"what": "outflows from funds", "direction": "down", "url": URL, "publisher": "Example",
                 "published_at": (NOW - timedelta(hours=2)).isoformat(), "quote": "q"}], **k}


class Mind:
    """The model: posts, then cases."""

    def __init__(self, post=POST, case_=None):
        self.post, self.case, self.posts, self.cases = post, case_ or case(), 0, []

    def btc_calls_left(self):
        return 9

    def btc_left(self):
        return {"posts": 120, "cases": 9}

    async def btc_ready(self):
        return True

    async def btc_post_json(self, system, user, schema, usable=bool):
        """The same answer for every post of the call."""
        self.posts += 1
        if isinstance(self.post, str):
            return None, "m", self.post, 0.0
        return {"posts": [{"n": n, **self.post} for n in range(1, user.count("POST ") + 1)]}, "m", None, .001

    async def btc_case_json(self, prompt, extract_of, schema):
        self.cases.append(prompt + extract_of("note", [(URL, "Example")]))
        return (None, self.case, 0.0) if isinstance(self.case, str) else (self.case, None, .05)


class Trades:
    def __init__(self):
        self.rows, self.fail = {}, False

    async def open_paper_trades(self, key):
        assert key == ACCOUNT
        return None if self.fail else [dict(r) for r in self.rows.values() if r["status"] == "open"]

    async def paper_trades_of(self, key):
        return None if self.fail else [dict(r) for r in self.rows.values()]

    async def upsert_paper_trade(self, row):
        if not self.fail:
            self.rows[row["trade_id"]] = json.loads(json.dumps(row))
        return not self.fail


async def rig(clock, mind=None, **s):
    st = replace(DEFAULTS, btc=BtcSettings(**s))
    given = []

    class Alerts:
        async def send(self, alert, at, told):
            given.append(alert)
            return True, None

    async def fetch(url):
        return PageTime(NOW - timedelta(hours=2), True, url)
    b = B.BtcListener(price=price_at(clock), forums=Threads(), llm=mind or Mind(), store=Store(),
                      settings=lambda: st, clock=clock, cases=True, alerts=Alerts(), fetch=fetch,
                      book=BtcBook(Trades(), lambda: st.btc))
    await b.book.load()
    b.running = True
    b.given = given
    return b


async def read(b):
    """One call for posts now, whenever the last one was."""
    b._posts_from = b._clock()
    return await b.read_posts()


def post(clock, key="1", who="cz_binance", text="We halt withdrawals for now", platform="x"):
    return RawItem(platform=platform, item_key=key, headline=text, text=text, heard_at=clock(),
                   published_at=clock(), author=who, url="https://x.com/1")


# ------------------------------------------------------------- the case --

def clue(voice="@a", d="down", m=0.7, at=NOW):
    return C.Clue(voice, at, voice, d, m, "g")


SRC = [{"url": URL, "direction": "down", "verified": True}]


@pytest.mark.parametrize("raw,clues,src,want,limit", [
    (case(), [clue()], SRC, 0.8, None),
    (case(), [clue()], [], C.ONE_VOICE_MAX, "only one source"),
    (case(), [], [], C.ONE_VOICE_MAX, "no checked source"),
    (case(), [clue(), clue("@b", "up"), clue("@c", "up")], SRC, C.CONTESTED_MAX, "2 against, 2 for"),
    (case(direction="none"), [clue()], SRC, 0.0, None),
    (case(reasons=1), [clue()], SRC, C.ONE_VOICE_MAX, "only one reason"),
    (case(reasons="many"), [clue()], SRC, C.ONE_VOICE_MAX, "only one reason"),
    (case(reasons=1), [clue(m=0.85)], SRC, 0.8, None),         # one event, but a big one
    (case(), [clue()], [{**SRC[0], "verified": False}], C.ONE_VOICE_MAX, "only one source"),
])
def test_the_models_number_is_held_down(raw, clues, src, want, limit):
    c = C.weigh(raw, clues, src)
    assert c.conviction == want and c.said == 0.8
    assert (limit is None and not c.limits) or limit in " ".join(c.limits)


def test_an_unusable_case_is_not_a_case_and_one_newsroom_is_one_voice():
    for bad in (None, [], {"direction": "sideways", "conviction": 1}, case(conviction="high"),
                case(conviction=float("nan"))):
        assert C.weigh(bad, [], []) is None
    assert (C.voice_of("x", "CoinDesk") == "coindesk.com"
            and C.voice_of("news", "theblock.co") == C.voice_of("x", "TheBlockCo"))
    c = C.weigh(case(), [clue("news.example")], SRC)
    assert c.voices == ["news.example"] and c.conviction == C.ONE_VOICE_MAX
    # an X post found by the search is no second voice: its link proves nothing
    x = [{"url": "https://x.com/saylor/status/1874000000000000000", "direction": "down", "verified": True}]
    c = C.weigh(case(reasons=1), [clue("@saylor", m=0.85)], x)
    assert c.voices == ["@saylor"] and c.conviction == C.ONE_VOICE_MAX
    # one house is one voice, by account or by site; a percentage is not certainty
    assert C.houses(["@cz_binance", "@_richardteng", "@heyibinance"]) == 1
    assert C.houses(["@watcherguru", "watcher.guru"]) == 1
    assert C.houses(["@reuters", "reuters.com", "www.bbc.co.uk"]) == 2
    assert C.weigh(case(conviction=35), [], []) is None
    assert B.parse_read({**POST, "materiality": 3}, "m") is None
    # the price itself is nobody's word
    c = C.weigh(case(), [clue(C.voice_of("price", None))], SRC)
    assert c.voices == ["news.example"]


# ---------------------------------------------------- post → case → signal --

async def test_a_key_figures_post_becomes_a_sell_a_mail_and_a_test_trade():
    clock = Clock(NOW)
    b = await rig(clock)
    b.on_post(post(clock))
    b.on_post(post(clock))                                         # the same one again
    assert await read(b) and not await read(b)
    f = next(iter(b.items.values()))
    assert f.outcome == "pending" and not f.steps[-1].name == "stock"
    b.settle()
    assert signal_of(b) is None                                    # no price check before the case
    assert await b.judge_next()
    assert [x.name for x in f.steps] == ["filter", "verdict", "case"] and f.steps[-1].ok
    assert "@cz_binance" in b._llm.cases[0]
    push(b.price, clock, 4, 99.0, 40.0, b.settle)
    assert signal_of(b) == "sell" and f.outcome == "would_trade"
    await b.send_alerts()
    assert b.given[0]["title"] == "Bitcoin SELL at $99" and b.given[0]["kind"] == "signal"
    assert b.given[0]["side"] == "sell" and b.given[0]["score"] == 80
    for words in ("money leaves", "80%", "@cz_binance, news.example", "withdrawals open again", URL,
                  "test trade only"):
        assert words in b.given[0]["text"]
    assert b.book.open["play_type"] == "spot_short"
    h = b.health()
    assert h["case"]["passed"] and h["book"]["open"]["side"] == "sell" and h["clues"]["down"] == 1


async def test_a_weak_case_ends_there_and_the_next_clue_waits_its_turn():
    clock = Clock(NOW)
    b = await rig(clock, Mind(case_=case(conviction=0.6)))
    b.on_post(post(clock)); await read(b); await b.judge_next()
    f = next(iter(b.items.values()))
    assert f.outcome == "noted" and "not strong enough" in f.steps[-1].reason
    clock.t += timedelta(minutes=5)
    b.on_post(post(clock, "2", "tether")); await read(b)
    assert len(b._llm.cases) == 1 and not b._judge                 # kept as a clue
    b._llm.post = {**POST, "materiality": 0.9}                     # … but big news is not held up
    b.on_post(post(clock, "3", "saylor")); await read(b)
    assert await b.judge_next()
    assert "@tether" in b._llm.cases[1] and "@cz_binance" in b._llm.cases[1]
    push(b.price, clock, 4, 99.0, 40.0, b.settle)
    assert signal_of(b) is None and not b._untold


async def test_small_clues_from_different_voices_add_up_to_a_case():
    clock = Clock(NOW)
    b = await rig(clock, Mind(post={**POST, "materiality": 0.4}))
    for i, who in enumerate(("a", "a", "b")):
        b.on_post(post(clock, str(i), who)); await read(b)
        clock.t += timedelta(minutes=2)
    assert not b._judge and {f.outcome for f in b.items.values()} == {"weak"}
    b.on_post(post(clock, "9", "c")); await read(b)
    assert len(b._judge) == 1                                      # three voices, the same way


async def test_the_case_may_turn_a_clue_round_and_unchecked_evidence_does_not_count():
    clock = Clock(NOW)
    old = {**case()["evidence"][0], "published_at": (NOW - timedelta(days=3)).isoformat()}
    b = await rig(clock, Mind(case_=case(evidence=[old, {"url": "javascript:1"}, "x"])))

    async def unread(url):
        return None
    b._fetch = unread
    b.on_post(post(clock)); await read(b); await b.judge_next()
    assert b.case["evidence"] == [] and b.case["conviction"] == C.ONE_VOICE_MAX
    b = await rig(clock, Mind(case_=case(direction="up")))
    b._llm.case["evidence"][0]["direction"] = "up"
    b.on_post(post(clock)); await read(b); await b.judge_next()
    f = next(iter(b.items.values()))
    assert f.outcome == "noted"                                    # one for, one against


async def test_a_search_result_is_shown_and_counted_under_its_real_address():
    clock = Clock(NOW)
    link = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
    b = await rig(clock, Mind(case_=case(evidence=[{**case()["evidence"][0], "url": link}])))

    async def fetch(url):
        return PageTime(NOW - timedelta(hours=1), True, "https://www.theblock.co/post/1")
    b._fetch = fetch
    b.on_post(post(clock)); await read(b); await b.judge_next()
    assert b.case["evidence"][0]["url"] == "https://www.theblock.co/post/1"
    assert b.case["voices"] == ["@cz_binance", "theblock.co"] and b.case["passed"]


async def test_used_up_reads_wait_say_why_and_end_as_a_clue():
    clock = Clock(NOW)
    b = await rig(clock, Mind(post=L.BTC_SPENT))
    b.on_post(post(clock))
    assert not await read(b) and "used up" in b.health()["posts"]["why"]
    clock.t += timedelta(minutes=61)
    await read(b)
    assert not b._posts and not b.items                            # an hour old: not read any more
    b = await rig(clock, Mind(case_=L.BTC_SPENT))
    b.on_post(post(clock)); await read(b)
    assert not await b.judge_next() and "used up" in b.health()["cases"]["why"]
    clock.t += timedelta(minutes=61)
    await b.judge_next()
    f = next(iter(b.items.values()))
    assert f.outcome == "noted" and "used up" in f.steps[-1].reason


async def test_a_case_that_fails_is_tried_three_times_then_said():
    clock = Clock(NOW)
    b = await rig(clock, Mind(case_="gemini error: timeout"))
    b.on_post(post(clock)); await read(b)
    b.on_post(post(clock, "2", text="Something else of weight", who="saylor"))
    b._llm.post = {**POST, "materiality": 0.9}
    await read(b)
    f = next(iter(b.items.values()))
    for wait in (0, 61, 301):                                      # an outage is not hammered
        clock.t += timedelta(seconds=wait)
        for _ in range(5):
            await b.judge_next()
    assert f.outcome == "error" and f.id not in b._judge
    assert len(b._llm.cases) <= 5                                  # two items, never at once


async def test_an_answer_that_breaks_the_check_counts_as_a_try():
    clock = Clock(NOW)
    b = await rig(clock)

    async def boom(*a):
        raise ValueError("x")
    b._checked = boom
    b.on_post(post(clock)); await read(b)
    for _ in range(12):
        await b.judge_next()
        clock.t += timedelta(minutes=3)
    assert len(b._llm.cases) == B.MAX_TRIES and not b._judge


async def test_bad_evidence_is_left_out_and_two_links_to_one_page_are_one():
    clock = Clock(NOW)
    e = case()["evidence"][0]
    g = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/"
    b = await rig(clock, Mind(case_=case(evidence=[
        {**e, "url": "https://[CoinDesk](https://x)"}, {**e, "url": g + "1"},
        {**e, "url": g + "2", "direction": "up"}, {**e, "url": URL, "direction": "up"}])))

    async def fetch(url):
        return PageTime(NOW - timedelta(hours=1), True, "https://a.example/1" if g in url else url)
    b._fetch = fetch
    b.on_post(post(clock)); await read(b); await b.judge_next()
    assert [(x["url"], x["direction"]) for x in b.case["evidence"]] == [
        ("https://a.example/1", "down"), (URL, "up")]
    b._llm.case = case(evidence=5)
    b._llm.post = {**POST, "materiality": 0.9}
    b.on_post(post(clock, "2", "saylor")); await read(b); await b.judge_next()
    assert b.case["evidence"] == []


async def test_a_case_without_a_price_says_so_and_a_long_wait_is_not_watched():
    clock = Clock(NOW)
    b = await rig(clock)
    b.on_post(post(clock)); await read(b)
    b.price.last = None
    await b.judge_next()
    assert b.case["passed"] and "Price unknown" in b._llm.cases[0]
    b = await rig(clock)
    b.on_post(post(clock)); await read(b)
    push(b.price, clock, 40, 100.0, 10.0)
    await b.judge_next()
    push(b.price, clock, 22, 100.0, 10.0, b.settle)
    f = next(iter(b.items.values()))
    assert f.outcome == "error" and "not checked in time" in f.steps[-1].reason


async def test_a_bad_answer_never_holds_up_the_next_posts():
    clock = Clock(NOW)
    b = await rig(clock)
    good, answers = b._llm.btc_post_json, [("bad llm output", 0.001), ("cost cap", 0.001)]

    async def reply(system, user, schema, usable=bool):
        if "gibberish" in user and answers:
            return None, "m", *answers.pop(0)
        return await good(system, user, schema)
    b._llm.btc_post_json = reply
    b.on_post(post(clock, "1", text="some gibberish words here"))
    assert not await b.read_posts() and "tried again" in b.last_error
    b.on_post(post(clock, "2", "saylor"))
    assert not await b.read_posts()                                # not before its time
    clock.t += timedelta(seconds=B.POST_AGAIN_S)
    assert await b.read_posts() and [x.item_key for x in b._posts] == ["1"]     # the new one first
    assert not await b.read_posts()                                # the odd one right after, apart
    assert b._post_tries and not b.posts_waiting                   # billed: a try, not a hold
    clock.t += timedelta(minutes=5)
    assert await b.read_posts() and not b._posts and not b._post_tries
    assert {f.item.item_key for f in b.items.values()} == {"1", "2"} and b.last_error is None


async def test_small_old_news_is_no_clue():
    clock = Clock(NOW)
    b = await rig(clock, Mind(post={**POST, "materiality": 0.4}))
    for i in range(5):
        b.on_post(replace(post(clock, str(i), f"voice{i}"), published_at=NOW - timedelta(hours=10)))
        await read(b)
    assert len(b.items) == 5 and not b._judge and not b._clues()


async def test_a_failed_post_is_tried_again_later_and_not_for_ever():
    clock = Clock(NOW)
    b = await rig(clock, Mind(post="gemini error: timeout"))
    b.on_post(post(clock))
    for n in range(1, B.POST_TRIES + 1):
        assert not await b.read_posts() and not await b.read_posts()
        assert b._llm.posts == n
        clock.t += timedelta(seconds=B.POST_AGAIN_S)
    assert not b._posts and "could not be read" in b.last_error


async def test_posts_without_a_direction_are_counted_and_not_kept():
    clock = Clock(NOW)
    b = await rig(clock, Mind(post={**POST, "direction": "none"}))
    b.on_post(post(clock, "1", text="https://t.co/x @you"))        # nothing to read
    b.on_post(post(clock, "2"))
    await read(b); await read(b)
    assert b._llm.posts == 1 and not b.items and b.health()["posts"]["heard"] == 2


def triage(**k):
    return Triage(**{"relevant": True, "materiality": 0.8, "market_wide": True, "market_direction": "down", "sectors": [],
                     "tickers": [], "gist": "the Fed signals more hikes", "model": "m", **k})


async def test_news_for_the_whole_market_is_a_clue_for_bitcoin_too():
    clock = Clock(NOW)
    b = await rig(clock)
    raw = post(clock, "77", "deitaone", "FED SIGNALS MORE HIKES")
    b.on_desk(FlowItem(id="x", ticker="*", day=NOW.date(), item=raw), triage())
    assert len(b._judge) == 1
    for t in (triage(materiality=0.6), triage(market_direction="none"), triage(market_wide=False)):
        assert B.macro_read(t) is None


# --------------------------------------- may be late: a hint, never a veto --

async def ready(clock, age=0, **c):
    """A strong case on a post published ``age`` minutes ago."""
    b = await rig(clock, Mind(case_=case(**c)))
    b.on_post(replace(post(clock), published_at=clock() - timedelta(minutes=age)))
    await read(b); await b.judge_next()
    return b, next(iter(b.items.values()))


def told(b):
    return b._untold[-1][1]


async def test_a_burst_before_we_heard_it_and_little_now_is_said_and_the_signal_still_given():
    clock = Clock(NOW - timedelta(minutes=40))
    price = price_at(clock)
    push(price, clock, 5, 98.0, 200.0)                             # the burst, when it came out
    push(price, clock, 35, 98.0, 10.0)                             # … and quiet since
    b, f = await ready(clock, age=38)
    b.price = price
    push(b.price, clock, 4, 97.5, 22.0, b.settle)
    assert signal_of(b) == "sell" and b.signal()["late"] is True
    assert "MAY BE LATE: volume peaked at 20x normal at 21:26 ET and is 1.6x now, quiet for 34 min" in f.steps[-2].reason
    assert "quiet for" in f.steps[-2].reason and told(b)["title"].endswith("(may be late)")
    assert "May be late: volume peaked" in told(b)["text"]


async def test_half_of_what_the_news_is_worth_is_a_hint_too():
    clock = Clock(NOW)
    b, f = await ready(clock, expected_move_pct=1.5)
    push(b.price, clock, 4, 99.0, 40.0, b.settle)
    assert signal_of(b) == "sell" and "of about 1.5% such news is worth" in f.steps[-2].reason
    assert f.steps[-2].data["late"] is True


async def test_a_move_that_has_just_begun_is_not_late_and_unknown_is_said():
    clock = Clock(NOW)
    b, f = await ready(clock)
    push(b.price, clock, 4, 99.0, 40.0, b.settle)
    assert signal_of(b) == "sell" and b.signal()["late"] is False and "LATE" not in f.steps[-2].reason
    assert "How far along: volume peaked" in told(b)["text"] and "may be late" not in told(b)["title"]
    clock = Clock(NOW)
    b, f = await ready(clock, age=20)
    for m in sorted(b.price.bars)[-45:-30]:
        del b.price.bars[m]                                        # a gap: no burst can be told
    push(b.price, clock, 4, 99.0, 40.0, b.settle)
    assert signal_of(b) == "sell" and "volume peaked" not in f.steps[-2].reason


@pytest.mark.parametrize("ahead", [1, 3, 5])
async def test_a_story_dated_ahead_of_the_clock_still_gives_its_signal(ahead):
    clock = Clock(NOW)
    b, f = await ready(clock, age=-ahead)
    push(b.price, clock, 2, 99.0, 40.0, b.settle)
    assert signal_of(b) == "sell"
    assert b.price.reading(clock() + timedelta(minutes=3)).volume_x is None


async def test_a_hint_that_breaks_is_never_in_the_way():
    clock = Clock(NOW)
    b, f = await ready(clock)
    b.price.burst = None
    push(b.price, clock, 4, 99.0, 40.0, b.settle)
    assert signal_of(b) == "sell" and "could not be measured" in f.steps[-2].reason


async def test_confirmed_only_off_the_live_stream_says_that():
    clock = Clock(NOW)
    b, f = await ready(clock)
    b.price.how = "polling"
    push(b.price, clock, 62, 99.0, 40.0, b.settle)
    assert f.outcome == "error" and "no live trade stream" in f.steps[-1].reason
    b.price.how = "stream"
    clock.t += timedelta(seconds=12)
    assert "more than 10 s old" in b.price.problem() and not b.price.fresh()


async def test_what_the_market_may_know_lowers_nothing():
    c = C.weigh(case(already_priced=True), [clue()], SRC)
    assert c.conviction == 0.8 and c.priced_in and c.expected_pct == 4 and not c.limits
    assert C.weigh(case(expected_move_pct="a lot"), [clue()], SRC).expected_pct is None


async def test_a_signal_needs_the_live_stream_and_a_trade_seconds_old():
    for spoil in (lambda b, clock: setattr(b.price, "how", "polling"),
                  lambda b, clock: setattr(clock, "t", clock.t + timedelta(seconds=11))):
        clock = Clock(NOW)
        b, f = await ready(clock)
        push(b.price, clock, 4, 99.0, 40.0)
        spoil(b, clock)
        b.settle()
        assert signal_of(b) is None and f.outcome == "pending"
        b.price.how = "stream"
        push(b.price, clock, 1, 98.9, 40.0, b.settle)
        assert signal_of(b) == "sell"


# ----------------------------------------------------- the price itself --

async def test_a_sharp_move_is_told_at_once_and_its_reason_looked_for():
    clock = Clock(NOW)
    b = await rig(clock)
    b.watch_move()
    assert not b._untold
    push(b.price, clock, 5, 98.5, 40.0)
    b.watch_move(); b.watch_move()
    await b.send_alerts()
    assert len(b.given) == 1 and "-1.5% in 15 minutes" in b.given[0]["title"]
    assert b.given[0]["kind"] == "warning" and "warning, not a signal" in b.given[0]["text"]
    f = next(iter(b.items.values()))
    assert f.item.platform == "price" and f.outcome == "pending" and signal_of(b) is None
    b._llm.case = case(evidence=[])                                # no reason found
    await b.judge_next()
    assert f.outcome == "noted" and b.case["voices"] == []


class Db:
    """simmer_alerts, as far as placing an alert needs it."""

    def __init__(self):
        self.rows, self.down = [], False

    async def select_many(self, table, select="*", filters=None, **kw):
        if "id" in filters:
            return None if self.down else [r for r in self.rows if f"eq.{r['id']}" == filters["id"]]
        kind = filters["payload->>kind"][3:]
        return None if self.down else [r for r in self.rows if f"eq.{r['user_id']}" == filters["user_id"]
                                       and r["payload"]["kind"] == kind and not r.get("replaced_at")]

    async def insert_unique(self, table, row):
        if self.down:
            return None
        if row["id"] in {r["id"] for r in self.rows}:
            return False                                           # the table's primary key
        self.rows.append(dict(row))
        return True

    async def update_rows(self, table, filters, patch):
        for r in self.rows:
            if r["id"] in filters["id"][4:-1].split(","):
                r.update(patch)
        return True


async def test_an_alert_is_a_row_like_any_other_and_a_failed_one_is_said_and_kept():
    clock, db, mailed = Clock(NOW), Db(), []
    b = await rig(clock)
    b._alerts = BtcAlerts(db, lambda: ["u1", " ", "u2"], mail=mailed.append)
    db.down = True
    b._tell("signal", "SELL", "why", side="sell", price=99.0, score=80.0)
    await b.send_alerts()
    assert "could not be read; it is tried again" in b.last_error and len(b._untold) == 1 and not mailed
    db.down = False
    await b.send_alerts()
    assert b.last_error is None and [r["user_id"] for r in db.rows] == ["u1", "u2"] == [m["user_id"] for m in mailed]
    row = db.rows[0]
    assert (row["state"], row["symbol"], row["score"], row["expiration"]) == ("bitcoin", "BTC-USD", 80.0, "2026-12-30")
    assert row["payload"]["text"].startswith("Wed Dec 30, 10:00 PM ET")   # when it was, however late it comes
    b._tell("warning", "moved", "t")                               # never hides the signal
    b._tell("signal", "BUY", "t", side="buy")                      # takes the last signal's place
    await b.send_alerts()
    assert [r["payload"]["title"] for r in db.rows if r["user_id"] == "u1" and not r.get("replaced_at")] == ["moved", "BUY"]
    b._alerts = BtcAlerts(db, lambda: [""])
    b._tell("warning", "w", "t")
    await b.send_alerts()
    assert "no admin user" in b.last_error
    clock.t += timedelta(hours=2)
    await b.send_alerts()
    assert not b._untold and b.last_error is None                  # nobody needs an old warning


async def test_an_admin_the_database_refuses_holds_up_nobody():
    class RowRefused(Exception):
        pass
    clock, db = Clock(NOW), Db()
    b = await rig(clock)
    b._alerts, db.RowRefused, real = BtcAlerts(db, lambda: ["bad", "u1"]), RowRefused, db.insert_unique

    async def refuse(table, row):
        if row["user_id"] == "bad":
            raise RowRefused
        return await real(table, row)
    db.insert_unique = refuse
    b._tell("signal", "BUY", "t", side="buy")
    b._tell("signal", "SELL", "t", side="sell")
    await b.send_alerts()
    assert [r["payload"]["title"] for r in db.rows] == ["BUY", "SELL"] and not b._untold
    assert "refused" in b.last_error


async def test_a_stop_right_after_the_write_does_not_write_it_again():
    clock, db, mailed = Clock(NOW), Db(), []
    b = await rig(clock)
    b._alerts = BtcAlerts(db, lambda: ["u1"], mail=mailed.append)
    b._tell("signal", "OLD", "t", side="sell")
    await b.send_alerts()
    real = db.update_rows

    async def stopped(*a):
        raise asyncio.CancelledError
    db.update_rows = stopped
    b._tell("signal", "BUY", "t", side="buy")
    with pytest.raises(asyncio.CancelledError):
        await b.send_alerts()
    db.update_rows = real
    await b.send_alerts()
    assert [m["payload"]["title"] for m in mailed] == ["OLD", "BUY"] and len(db.rows) == 2 and not b._untold


async def test_one_admin_who_has_it_is_not_told_twice():
    clock, db = Clock(NOW), Db()
    b = await rig(clock)
    b._alerts = BtcAlerts(db, lambda: ["u1", "u2"])
    real = db.insert_unique

    async def second_fails(table, row):
        return None if row["user_id"] == "u2" else await real(table, row)
    db.insert_unique = second_fails
    b._tell("signal", "SELL", "why", side="sell")
    await b.send_alerts()
    db.insert_unique = real
    await b.send_alerts()
    assert [r["user_id"] for r in db.rows] == ["u1", "u2"] and not b._untold


async def test_waiting_posts_are_read_in_one_call_and_the_days_calls_last_the_day():
    clock = Clock(NOW)
    b = await rig(clock, Mind(post={**POST, "direction": "none"}))
    b.on_post(post(clock, "0"))
    assert await b.read_posts() and b._llm.posts == 1              # at once after a quiet time
    for i in range(1, 21):
        b.on_post(post(clock, str(i)))
    assert not await b.read_posts()                                # … then they wait together
    clock.t += timedelta(minutes=5)
    assert await b.read_posts() and b._llm.posts == 2 and len(b._posts) == 5
    assert b.health()["posts"]["read"] == 16
    assert b._posts_gap(et(2026, 12, 31, 12, 0)) == 300            # plenty left
    b._llm.btc_left = lambda: {"posts": 24}
    assert b._posts_gap(et(2026, 12, 31, 12, 0)) == 1800           # 24 calls for 12 hours
    b._llm.btc_left = lambda: {"posts": 1}
    assert b._posts_gap(et(2026, 12, 31, 12, 0)) == B.POST_LATEST_S
    b._llm.btc_left = lambda: {"posts": None}
    assert b._posts_gap(et(2026, 12, 31, 12, 0)) == 300


async def test_the_model_is_told_what_bitcoin_is_moving_on():
    clock = Clock(NOW)
    b = await rig(clock, background="fear of X")
    assert "moving on: fear of X" in B.posts_prompt([post(clock)], NOW, "fear of X")[1] and "fear of X" in b._price_words()


def test_an_answer_that_mixes_up_the_posts_is_no_answer():
    ok = {"n": 2, **POST}
    assert list(B.parse_posts({"posts": [ok]}, "m", 2)) == [1] and B.parse_posts({"posts": []}, "m", 2) == {}
    for bad in (None, {}, {"posts": [ok, ok]}, {"posts": [{**ok, "n": 3}]}, {"posts": [{**ok, "n": True}]},
                {"posts": [POST]}, {"posts": ["x"]}):
        assert B.parse_posts(bad, "m", 2) is None
    got = B.parse_posts({"posts": [{**ok, "materiality": 7}, {**ok, "n": 1}]}, "m", 2)
    assert got[1] is None and got[0] is not None                   # its own fault, not the other's


async def test_a_post_that_breaks_every_answer_takes_no_other_with_it():
    clock = Clock(NOW)
    b = await rig(clock)
    good = b._llm.btc_post_json

    async def reply(system, user, schema, usable=bool):
        return (None, "m", "bad llm output", 0.001) if "gibberish" in user else await good(system, user, schema)
    b._llm.btc_post_json = reply
    for i in range(1, 12):
        b.on_post(post(clock, str(i), f"voice{i}", text="some gibberish here now" if i == 6 else "We halt withdrawals for now"))
    for _ in range(58):                                            # (an hour old it would go anyway)
        await b.read_posts()
        clock.t += timedelta(minutes=1)
    assert {f.item.item_key for f in b.items.values()} == {str(i) for i in range(1, 12) if i != 6} and not b._posts


async def test_a_restart_does_not_warn_of_the_same_move_again():
    clock = Clock(NOW)
    b = await rig(clock)
    push(b.price, clock, 5, 98.5, 40.0)
    b.watch_move()
    b._alarm_at = None
    b.watch_move()
    assert len(b._untold) == 1


# ------------------------------------------------------- the test trades --

async def test_a_test_trade_closes_at_its_stop_its_time_or_the_opposite_signal():
    s, db = BtcSettings(), Trades()
    k = BtcBook(db, lambda: s)
    assert k.signal("buy", 100.0, NOW, "w", "i") is None           # not loaded: none is booked
    assert await k.load()
    assert k.signal("buy", 100.0, NOW, "w", "i") and k.signal("buy", 101.0, NOW, "w", "j") is None
    assert k.tick(99.0, NOW) is None
    t = k.tick(97.9, NOW + timedelta(minutes=5))
    assert t["exit_reason"] == "stop" and t["realised_pct"] == -2.3 and t["realised_usd"] == -23.0
    k.signal("sell", 100.0, NOW, "w", "k")
    k.signal("buy", 98.0, NOW, "w", "l")                           # the opposite closes and turns
    assert k.closed == [-2.3, 1.8] and k.open["play_type"] == "spot_long"
    await k.save()
    again = BtcBook(db, lambda: s)                                 # a restart goes on with it
    await again.load()
    assert again.open["entry_premium"] == 98.0 and sorted(again.closed) == [-2.3, 1.8]
    t = again.tick(98.0, NOW + timedelta(hours=25))
    assert t["exit_reason"] == "time" and t["detail"]["unwatched"] and t["realised_pct"] == -0.2
    p = again.public(None)
    assert p["n"] == 3 and p["wins"] == 1 and p["open"] is None


async def test_a_short_restart_is_not_a_gap_and_an_unread_book_does_nothing():
    db = Trades()
    k = BtcBook(db, BtcSettings)
    await k.load()
    k.signal("buy", 100.0, NOW, "w", "i", {"thesis": "x"})
    for m in range(1, 31):
        k.tick(101.0, NOW + timedelta(minutes=m))
        await k.save()
    row = next(iter(db.rows.values()))
    assert row["detail"]["best_pct"] == 1.0 and row["detail"]["case"] == {"thesis": "x"}
    k2 = BtcBook(db, BtcSettings)
    assert k2.public(None)["read"] is False
    await k2.load()
    k2.tick(100.5, NOW + timedelta(minutes=31))
    assert "unwatched" not in k2.open["detail"] and k2.open["detail"]["best_pct"] == 1.0
    k.restart()
    assert k.tick(50.0, NOW + timedelta(hours=30)) is None and not k._dirty


async def test_a_trade_closed_while_another_is_saved_is_saved_closed():
    db = Trades()
    k = BtcBook(db, BtcSettings)
    await k.load()
    k.signal("buy", 100.0, NOW, "w", "i")
    k.signal("sell", 100.0, NOW, "w", "j")                         # closes one, opens another
    plain = db.upsert_paper_trade

    async def slow(row):
        if k.open is not None:
            k.tick(103.0, NOW + timedelta(minutes=1))              # the other hits its stop now
        return await plain(row)
    db.upsert_paper_trade = slow
    await k.save(); await k.save()
    assert not k._dirty and {r["status"] for r in db.rows.values()} == {"closed"}


async def test_unreadable_or_unsaved_trades_are_said():
    db = Trades()
    db.fail = True
    k = BtcBook(db, BtcSettings)
    assert not await k.load() and "could not be read" in k.public(None)["fault"]
    db.fail = False
    await k.load()
    k.signal("buy", 100.0, NOW, "w", "i")
    db.fail = True
    await k.save()
    k.restart()
    assert k.loaded and "could not be saved" in k.fault            # not read again over it
    db.fail = False
    await k.save()
    assert k.fault is None and len(db.rows) == 1


# ----------------------------------------------------------- newsrooms, crowd --

RSS = """<rss><channel><item><title>Fund outflows &amp; fear</title><link>https://a.b/1</link>
<guid>g1</guid><pubDate>Thu, 31 Dec 2026 02:50:00 +0000</pubDate><description>&lt;p&gt;Much left.&lt;/p&gt;
</description></item><item><title>Old</title><link>https://a.b/0</link>
<pubDate>Wed, 30 Dec 2026 02:50:00 +0000</pubDate></item><item><title>No date</title></item>
</channel></rss>""".encode()


async def test_a_newsrooms_fresh_items_are_heard_and_a_broken_feed_is_said():
    async def get(url):
        return (200, RSS) if "theblock" in url else (200, b"<html>") if "decrypt" in url else (503, None)
    n = E.Newsrooms(get=get, clock=lambda: NOW)
    got = await n.check(timedelta(hours=1))
    assert [(x.headline, x.author, x.platform) for x in got] == [
        ("Fund outflows & fear", "theblock.co", "news")]
    assert "Much left." in got[0].text and got[0].url == "https://a.b/1"
    assert "503" in n.faults["cointelegraph.com"] and "could not be read" in n.faults["decrypt.co"]
    assert E.parse_feed(b'<!DOCTYPE r [<!ENTITY a "b">]><rss><channel/></rss>', "s", NOW) is None


async def test_the_crowd_in_words():
    ms = NOW.timestamp() * 1000
    said = {"fear": {"data": {"value": 12, "value_classification": "Extreme fear"}},
            "funding": {"code": "0", "data": [{"fundingRate": "-0.00007"}]},
            "open-interest": {"code": "0", "data": [[str(ms), "1100000000", "1"],
                                                    [str(ms - 86400_000), "1000000000", "1"]]},
            "liquidation": {"code": "0", "data": [{"details": [
                {"ts": str(ms - 1000), "sz": "1000", "bkPx": "50000", "posSide": "long"},
                {"ts": str(ms - 7200_000), "sz": "1000", "bkPx": "50000", "posSide": "short"}]}]}}

    async def get(url):
        return 200, json.dumps(next(v for k, v in said.items() if k in url)).encode()
    clock = Clock(NOW)
    c = E.Crowd(get=get, clock=clock)
    await c.check()
    assert c.faults == {} and c.words() == (
        "fear and greed 12 of 100 (extreme fear); holding a bet costs -0.0070% per 8 h (sellers pay "
        "buyers); open bets $1.10B (+10.0% in 24 h); forced out in the last hour: $0.50M of buyers, "
        "$0.00M of sellers")
    clock.t += timedelta(minutes=31)
    assert c.words() == ""                                         # old numbers are not said
    for k in said:
        said[k] = {"code": "1", "data": None}
    await c.check()
    assert set(c.faults) == set(E.CROWD)


# --------------------------------------------- who is followed, and when --

def test_the_settings():
    s, w = parse({"btc": {"x_handles": ["@Saylor", "saylor", ""], "case_min": 0.7, "stop_pct": 900}})
    assert s.btc.x_handles == ("saylor",) and s.btc.case_min == 0.7 and s.btc.stop_pct <= 50 and w
    s, w = parse({"btc": {"x_handles": "saylor"}})
    assert s.btc.x_handles == BtcSettings().x_handles and w
    assert "geminiapp" not in BtcSettings().x_handles              # Google's, not the exchange


def test_benzinga_lets_the_coin_through_and_x_follows_its_accounts():
    x = XStreamListener(SimpleNamespace(), limits=None)
    x.set_targets(Targets(symbols=frozenset(), x_handles={}, btc_handles=frozenset({"saylor"})))
    assert x.follows("@Saylor")
    from app.path_a.listen.listeners.alpaca_news import COIN_SYMBOLS
    m = {"T": "n", "id": 1, "headline": "Bitcoin falls", "symbols": ["BTCUSD"],
         "created_at": NOW.isoformat()}
    assert parse_news(m, frozenset({"NVDA"}), NOW) is None
    assert parse_news(m, frozenset({"NVDA"}) | COIN_SYMBOLS, NOW).symbols == ("BTCUSD",)


async def test_a_story_of_the_night_is_new_to_the_stocks_in_the_morning():
    from app.path_a.listen.listeners.alpaca_news import AlpacaNewsListener
    a, got = AlpacaNewsListener(SimpleNamespace()), []

    async def emit(i):
        got.append(i.symbols)
    both = {"T": "n", "id": 1, "headline": "x", "symbols": ["NVDA", "BTCUSD"], "created_at": NOW.isoformat()}
    nv = {**both, "id": 2, "symbols": ["NVDA"]}
    a.set_targets(Targets(symbols=frozenset()))
    for m in (both, nv, both):
        await a._handle(m, emit)
    assert got == [("BTCUSD",)]
    a.set_targets(Targets(symbols=frozenset({"NVDA"})))
    for m in (both, nv, nv):
        await a._handle(m, emit)
    assert len(got) == 3


def test_bitcoins_accounts_count_once_towards_the_limit():
    from app.path_a.listen.models import SourceRow
    from app.path_a.listen.service import build_targets
    rows = [SourceRow("NVDA", "x", h) for h in ("saylor", "s1", "s2", "s3")]
    gone = []
    t = build_targets(["NVDA"], rows, max_x_handles=4, dropped=gone, btc=frozenset({"saylor", "cftc"}))
    assert set(t.x_handles) | t.btc_handles == {"saylor", "cftc", "s1", "s2"}
    assert "saylor" in t.x_handles and gone == ["NVDA:@s3"]


def ears(clock, switch=True):
    svc, state, box = btc_svc(clock, switch)
    got = []
    svc.parts.btc.on_post = got.append
    return svc, state, box, got


async def test_at_night_x_and_benzinga_stay_open_for_bitcoin_alone():
    clock = Clock(et(2026, 12, 22, 15, 59))
    svc, state, box, got = ears(clock)
    x, bz = svc.parts.listeners["x"], svc.parts.listeners["benzinga"]
    await svc.step(); await tick()
    assert "saylor" in x.targets.btc_handles and "NVDA" in bz.targets.symbols
    clock.t = et(2026, 12, 22, 16, 1)
    await svc.step(); await tick()
    assert not svc.active and (x.runs, x.cancelled, bz.cancelled) == (1, 0, 0)   # one connection
    assert x.targets.symbols == frozenset() and "saylor" in x.targets.btc_handles
    svc.parts.router.route = None                                  # nothing may reach the stocks
    await x.queue.put(post(clock, who="deitaone")); await tick()
    assert [i.author for i in got] == ["deitaone"]
    fed = {f["key"]: f for f in svc.btc_block()["fed_by"]}
    assert fed["x"]["state"] == "on" and fed["x"]["fault"] is None
    x.health = lambda: {"state": "no_credit", "detail": "add credits"}
    assert {f["key"]: f for f in svc.btc_block()["fed_by"]}["x"]["fault"] == "add credits"
    await svc.set_btc_all_hours(False)
    assert x.cancelled == 1 and bz.cancelled == 1
    x.targets = None
    await svc.set_btc_all_hours(True)                              # the right accounts, at once
    assert x.targets.symbols == frozenset() and "saylor" in x.targets.btc_handles
    await tick()
    assert x.runs == 2
    state.held = False
    await svc.step()
    assert x.cancelled == 2
    await svc.shutdown()


async def test_in_market_hours_its_accounts_are_its_own_and_the_rest_goes_to_the_stocks():
    clock = Clock(et(2026, 12, 22, 20, 0))
    svc, state, box, got = ears(clock)
    await svc.step(); await tick()
    x = svc.parts.listeners["x"]
    assert x.runs == 1 and not x.targets.symbols
    clock.t = et(2026, 12, 23, 10, 0)
    await svc.step(); await tick()
    assert x.runs == 1 and "NVDA" in x.targets.symbols             # the same run goes on
    routed = []

    async def route(item):
        routed.append(item)
        return []
    svc.parts.router.route = route
    await svc.emit(post(clock, "1", "saylor"))
    await svc.emit(post(clock, "2", "nvidia"))
    await svc.emit(replace(post(clock, "3", None, platform="benzinga"), symbols=("BTCUSD", "NVDA")))
    assert [i.item_key for i in got] == ["1", "3"] and [i.item_key for i in routed] == ["2", "3"]
    await svc.shutdown()


@pytest.mark.parametrize("kind", ["posts", "cases"])
async def test_the_daily_number_of_posts_and_cases_survives_a_restart(kind):
    clock = Clock(NOW)
    saved = Saved(NOW)

    async def read(llm):
        if kind == "posts":
            return (await llm.btc_post_json("s", "u", B.SCHEMA))[2]
        return (await llm.btc_case_json("p", lambda n, l: "q", C.CASE_SCHEMA))[1]

    def made():
        llm = engine(saved, clock)
        s = replace(llm._s(), btc=BtcSettings(posts_daily=2, cases_daily=2))
        llm._s = lambda: s
        llm.set_window(lambda: False) if hasattr(llm, "set_window") else None
        return llm
    a = made()
    assert await read(a) is None and a.btc_left()[kind] == 1
    b = made()
    assert await read(b) is None and await read(b) == L.BTC_SPENT
    assert b.btc_calls_left() is None                              # the thread reads are their own


async def test_posts_go_to_a_free_model_and_to_the_cheap_one_only_when_that_fails():
    llm, asked = engine(Saved(NOW), Clock(NOW)), []
    free = [({"posts": []}, None, "free"), (None, "free tier busy", ""), ({"odd": 1}, None, "free")]

    async def free_json(*a, **kw):
        asked.append("free")
        return free.pop(0)

    async def desk_json(*a, **kw):
        asked.append("cheap")
        return {"posts": []}, None, "cheap", "gemini", 0.001
    llm.free_json, llm.desk_json = free_json, desk_json
    usable = lambda d: "posts" in d                                # noqa: E731
    got = [await llm.btc_post_json("s", "u", B.POSTS_SCHEMA, usable=usable) for _ in range(3)]
    assert [(g[1], g[3]) for g in got] == [("free", 0.0), ("cheap", 0.001), ("cheap", 0.001)]
    assert asked == ["free", "free", "cheap", "free", "cheap"]


async def test_an_empty_answer_of_the_free_model_is_an_answer():
    clock = Clock(NOW)
    llm, paid = engine(Saved(NOW), clock), []

    async def free_json(*a, stage, **kw):
        assert stage == "listen_btc_post_free"                     # not counted as one of the day's calls
        return {"posts": []}, None, "x:free"

    async def desk_json(*a, **kw):
        paid.append(1)
        return None, "cost cap", "", "gemini", 0.0
    llm.free_json, llm.desk_json = free_json, desk_json
    b = await rig(clock, llm)
    b.on_post(post(clock))
    assert await b.read_posts() and not paid and b.read_posts_n == 1 and not b._posts
    assert B.parse_read(POST, "z-ai/glm:free")[0].tier == "free"


async def test_an_older_signal_never_takes_a_newer_ones_place():
    clock, db = Clock(NOW), Db()
    b = await rig(clock)
    b._alerts = BtcAlerts(db, lambda: ["u1"])
    b._tell("signal", "BUY", "t", side="buy")
    b._tell("warning", "moved", "t")
    b._tell("signal", "SELL", "t", side="sell")
    real, n = db.insert_unique, []

    async def first_fails(table, row):
        n.append(1)
        return None if len(n) == 1 else await real(table, row)
    db.insert_unique = first_fails
    await b.send_alerts()
    assert [r["payload"]["title"] for r in db.rows] == ["moved"]    # the SELL waits for the BUY
    await b.send_alerts()
    assert [r["payload"]["title"] for r in db.rows if not r.get("replaced_at")] == ["moved", "SELL"]


async def test_one_outage_does_not_make_new_posts_wait():
    clock = Clock(NOW)
    b = await rig(clock)
    good, down = b._llm.btc_post_json, [True]

    async def reply(*a, usable=bool):
        return (None, "m", "gemini error: timeout", 0.0) if down and down.pop() else await good(*a)
    b._llm.btc_post_json = reply
    for i in range(12):
        b.on_post(post(clock, str(i), f"v{i}"))
    assert not await b.read_posts() and len(b._posts) == 12
    b.on_post(post(clock, "new", "saylor"))
    clock.t += timedelta(minutes=5)
    assert await b.read_posts() and not b._posts                   # all of them in one call


async def test_new_posts_never_keep_a_failed_one_from_its_turn():
    clock = Clock(NOW)
    b = await rig(clock)
    good = b._llm.btc_post_json

    async def reply(system, user, schema, usable=bool):
        return (None, "m", "bad llm output", 0.0) if "gibberish" in user else await good(system, user, schema)
    b._llm.btc_post_json = reply
    for i in range(6):
        b.on_post(post(clock, f"old{i}", f"v{i}", text="some gibberish here now" if i == 2 else "We halt withdrawals for now"))
    await b.read_posts()
    worst = timedelta(0)
    for k in range(30):                                            # a new one every minute
        clock.t += timedelta(minutes=1)
        b.on_post(post(clock, f"new{k}", f"n{k}"))
        await b.read_posts()
        worst = max([worst, *(clock() - x.heard_at for x in b._posts if x.item_key.startswith("new"))])
    read_ids = {f.item.item_key for f in b.items.values()}
    assert {f"old{i}" for i in (0, 1, 3, 4, 5)} <= read_ids and worst <= timedelta(minutes=6)


async def test_an_outage_of_some_minutes_loses_no_post():
    clock = Clock(NOW)
    b = await rig(clock)
    good = b._llm.btc_post_json

    async def reply(*a, usable=bool):
        return (None, "m", "gemini error: timeout", 0.0) if clock() < NOW + timedelta(minutes=11) else await good(*a)
    b._llm.btc_post_json = reply
    for i in range(15):
        b.on_post(post(clock, str(i), f"v{i}"))
    for _ in range(60):
        await b.read_posts()
        clock.t += timedelta(minutes=1)
    assert len(b.items) == 15


def test_the_background_ages():
    s = BtcSettings(background="fear of X", background_on="2026-12-01")
    assert s.background_at(NOW) == "fear of X" and replace(s, background_days=10).background_at(NOW) == ""
    assert replace(s, background_on="soon").background_at(NOW) == ""
    got, warn = parse({"btc": {"background": "a  b", "background_on": "2027-02-31"}}), None
    got = got[0] if isinstance(got, tuple) else got
    assert got.btc.background == "a b" and got.btc.background_on == BtcSettings().background_on


async def against(clock, b, answer, judged=True):
    """A post the other way, heard after the first one's case."""
    push(b.price, clock, 6, 100.0, 10.0, b.settle)
    b._llm.post = {**POST, "direction": "up"}
    b._llm.case = answer
    b.on_post(post(clock, "other", "saylor"))
    assert await b.read_posts()
    if judged:
        await b.judge_next()
    return next(x for x in b.items.values() if x.item.item_key == "other")


@pytest.mark.parametrize("answer,judged", [
    (None, False),                                                 # waiting for its case
    ("gemini error: timeout", True),                               # its case failed
    (case(direction="up", conviction=0.5), True),                  # weighed: too weak
    (case(direction="none", conviction=0.0), True)])
async def test_one_post_against_it_never_stops_a_signal(answer, judged):
    clock = Clock(NOW)
    b, f = await ready(clock)
    await against(clock, b, answer or case(), judged)
    push(b.price, clock, 4, 99.0, 40.0, b.settle)
    assert signal_of(b) == "sell" and f.outcome == "would_trade"


def turned():
    """A strong case for "up", from two pages."""
    e = {**case()["evidence"][0], "direction": "up"}
    return {**case(direction="up", conviction=0.9), "evidence": [e, {**e, "url": "https://other.example/b"}]}


@pytest.mark.parametrize("price,want", [(99.0, None), (101.0, "buy")])
async def test_when_all_the_news_weighed_again_turns_the_newest_weighing_counts(price, want):
    clock = Clock(NOW)
    b, f = await ready(clock)
    o = await against(clock, b, turned())
    assert next(s for s in o.steps if s.name == "case").ok
    push(b.price, clock, 4, price, 40.0, b.settle)
    assert signal_of(b) == want
    push(b.price, clock, 60, price, 10.0, b.settle)
    assert f.outcome == "unconfirmed" and f.steps[-1].reason.endswith("now says the opposite")


async def test_no_older_signal_after_the_newer_opposite_one():
    clock = Clock(NOW)
    b, f = await ready(clock)
    await against(clock, b, turned())
    push(b.price, clock, 4, 101.0, 40.0, b.settle)
    push(b.price, clock, 6, 98.0, 60.0, b.settle)
    assert signal_of(b) == "buy" and f.outcome != "would_trade"


async def test_a_case_that_failed_for_good_stops_nothing():
    clock = Clock(NOW)
    b, f = await ready(clock)
    o = await against(clock, b, "gemini error: timeout", judged=False)
    for _ in range(B.MAX_TRIES):
        b._cases_from = clock()
        b._case_next.clear()
        await b.judge_next()
    push(b.price, clock, 4, 99.0, 40.0, b.settle)
    assert o.outcome == "error" and signal_of(b) == "sell"


@pytest.mark.parametrize("looked_up", [True, False])
async def test_an_alert_whose_answer_was_lost_is_one_row_and_one_mail(looked_up):
    clock, db, mailed = Clock(NOW), Db(), []
    b = await rig(clock)
    b._alerts = BtcAlerts(db, lambda: ["u1"], mail=mailed.append)
    b._tell("signal", "OLD", "t", side="sell")
    await b.send_alerts()
    write, look, lost = db.insert_unique, db.select_many, []

    async def no_answer(table, row):
        assert await write(table, row)
        lost.append(row["id"])
        return None

    async def down(table, select="*", filters=None, **kw):
        return None if lost and "id" in (filters or {}) else await look(table, select, filters, **kw)
    db.insert_unique = no_answer
    if not looked_up:
        db.select_many = down
    b._tell("signal", "BUY", "t", side="buy")
    await b.send_alerts()
    assert len(mailed) == (2 if looked_up else 1)                  # known at once, or at the next try
    db.insert_unique, db.select_many = write, look
    await b.send_alerts()
    await b.send_alerts()
    assert [m["payload"]["title"] for m in mailed] == ["OLD", "BUY"] and not b._untold
    assert [r["payload"]["title"] for r in db.rows] == ["OLD", "BUY"] and len(lost) == 1
    assert [bool(r.get("replaced_at")) for r in db.rows] == [True, False]
