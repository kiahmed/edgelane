"""Coverage labels: which of a ticker's listed sources are actually read (owner,
2026-12-24). Admin Listeners page; nothing here changes what is listened to."""
from __future__ import annotations

from datetime import date, datetime, timezone

from app.path_a.listen import coverage as C
from app.path_a.listen.listeners.edgar import EdgarListener
from app.path_a.listen.listeners.wires import WiresListener
from app.path_a.listen.listeners.x_stream import XStreamListener
from app.path_a.listen.models import SourceRow, Targets
from tests.path_a.listen.test_api import auth_on  # noqa: F401  (fixture)
from tests.path_a.listen.test_service import FakeListener, FakeStore, make


class X:
    def __init__(self, *handles):
        self.h = set(handles)

    def follows(self, h):
        return h in self.h


class Wires:
    def __init__(self, **states):
        self.states = states

    def feed_names(self):
        return ("prnewswire", "businesswire")

    def feed_states(self):
        return dict(self.states)


class Edgar:
    def __init__(self, known=True):
        self.known = known

    def covers(self, t):
        return self.known


UP = {"x": "up", "wires": "up", "edgar": "up", "benzinga": "up"}
LISTENERS = {"x": X("moderna_tx", "megtirrell"), "wires": Wires(), "edgar": Edgar(),
             "benzinga": object()}
MRNA = [
    SourceRow("MRNA", "ir", "https://investors.modernatx.com/news"),
    SourceRow("MRNA", "web", "https://investors.modernatx.com"),
    SourceRow("MRNA", "wire", "Business Wire"),
    SourceRow("MRNA", "wire", "GlobeNewswire"),
    SourceRow("MRNA", "wire", "PR Newswire"),
    SourceRow("MRNA", "x", "moderna_tx"),
    SourceRow("MRNA", "x", "megtirrell", enabled=False),
    SourceRow("MRNA", "x", "adamfeuerstein"),
    SourceRow("MRNA", "x", "johncendpts"),
]
LAST = C.last_heard([
    {"platform": "x", "author": "Moderna_TX", "heard_at": "2026-12-24T16:05:02+00:00"},
    {"platform": "x", "author": "moderna_tx", "heard_at": "2026-12-23T15:00:00+00:00"},
    {"platform": "wire", "author": "prnewswire", "heard_at": "2026-12-22T13:00:00+00:00"},
    {"platform": "benzinga", "author": "fiscal.ai", "heard_at": "2026-12-23T12:00:00+00:00"},
    {"platform": "tape", "author": None, "heard_at": "2026-12-24T15:00:00+00:00"},
    {"platform": "x", "author": "x", "heard_at": None}, "junk",
])


def cover(rows=MRNA, **kw):
    base = dict(watched=True, listeners=LISTENERS, states=UP, last=LAST,
                dropped=["MRNA:@johncendpts"], x_cap=200)
    base.update(kw)
    return C.ticker_coverage("MRNA", rows, **base)


def test_each_source_is_labelled_read_live_or_listed_only():
    rows, summary = cover()
    by = {(s.platform, s.handle): r for s, r in zip(MRNA, rows)}
    # the company's own pages are kept for reference: not read, and not a fault
    assert by[("ir", MRNA[0].handle)]["state"] == "reference"
    assert "the company's own website" in by[("ir", MRNA[0].handle)]["text"]
    assert by[("web", MRNA[1].handle)]["state"] == "reference"
    assert by[("wire", "Business Wire")] == {
        "state": "live", "last_at": None,
        "text": "Read from the wire's general feed; a release is matched by its exchange "
                "tag or the company name."}
    assert by[("wire", "PR Newswire")]["state"] == "live"
    assert by[("wire", "PR Newswire")]["last_at"] == "2026-12-22T13:00:00+00:00"
    g = by[("wire", "GlobeNewswire")]
    assert g["state"] == "listed" and "refuses automated readers" in g["text"]
    m = by[("x", "moderna_tx")]
    assert m["state"] == "live" and m["last_at"] == "2026-12-24T16:05:02+00:00"   # newest
    assert by[("x", "megtirrell")] == {"state": "off", "text": "Switched off by hand.",
                                       "last_at": None}
    assert by[("x", "adamfeuerstein")] == {"state": "held", "last_at": None, "transient": True,
                                            "text": "Not in the X stream's rules yet."}
    cap = by[("x", "johncendpts")]
    assert cap["state"] == "held" and cap["text"] == \
        "Over the limit of 200 X accounts, so it is not followed."
    assert {k: summary[k] for k in ("live", "listed", "off", "held", "reference")} == \
        {"live": 3, "listed": 1, "off": 1, "held": 2, "reference": 2}
    assert summary["not_read"] == 3                        # listed + held: the faults
    assert summary["last_known"] is True and summary["lookback_days"] == 30


def test_the_feeds_read_for_every_watched_ticker():
    _, summary = cover()
    feeds = {f["key"]: f for f in summary["feeds"]}
    assert list(feeds) == ["benzinga", "edgar"]           # both wires are listed rows
    assert feeds["benzinga"]["name"] == "Benzinga" and feeds["benzinga"]["state"] == "live"
    assert feeds["benzinga"]["last_at"] == "2026-12-23T12:00:00+00:00"
    assert feeds["edgar"]["state"] == "live" and feeds["edgar"]["last_at"] is None
    # a ticker with no wire rows: the general wire feeds are shown here
    _, s2 = cover(rows=[SourceRow("MRNA", "x", "moderna_tx")])
    assert [f["name"] for f in s2["feeds"]] == ["Benzinga", "SEC filings", "Business Wire",
                                                "PR Newswire"]
    assert s2["feeds"][3]["last_at"] == "2026-12-22T13:00:00+00:00"
    # no SEC company number (a fund): said so — not "read live", and not a fault
    _, s3 = cover(listeners={**LISTENERS, "edgar": Edgar(False)})
    e = next(f for f in s3["feeds"] if f["key"] == "edgar")
    assert e["state"] == "na" and "No SEC company number" in e["text"]
    assert e["state"] not in C.FAULTS
    _, s4 = cover(listeners={**LISTENERS, "edgar": Edgar(None)})     # list not read yet
    assert next(f for f in s4["feeds"] if f["key"] == "edgar")["state"] == "live"


def test_a_listener_that_delivers_nothing_is_not_called_live():
    for state, words in (("off", "is switched off"), ("no_key", "has no key"),
                         ("key_rejected", "has a key the provider rejects"),
                         ("no_credit", "is out of credit"), ("down", "is down right now"),
                         ("capped", "today's limit")):
        rows, summary = cover(states={**UP, "x": state, "benzinga": state})
        m = rows[5]
        assert m["state"] == "held" and words in m["text"] and m["text"].startswith("The X")
        assert m["last_at"] == "2026-12-24T16:05:02+00:00"        # still shown
        assert m["transient"] is True             # the listener's own pill carries it
        assert summary["feeds"][0]["state"] == "held"
        assert rows[2]["state"] == "live"                         # the wires are fine
    # closed for the night / starting: still the source's label, nothing is broken
    for state in ("closed", "starting", "up", "fallback", "unknown"):
        assert cover(states={**UP, "x": state})[0][5]["state"] == "live"
    # no such listener at all
    rows, _ = cover(states={"wires": "up"}, listeners={"wires": Wires()})
    assert rows[5]["state"] == "held" and rows[5]["text"] == "The X listener is not running."
    assert rows[2]["state"] == "live"
    rows, _ = cover(states={"x": "up"}, listeners={"x": X("moderna_tx")})
    assert rows[2]["state"] == "listed"                           # no wire feed is polled


def test_an_unwatched_ticker_and_unknown_deliveries():
    rows, summary = cover(watched=False)
    assert rows[5]["state"] == "held" and "not watched" in rows[5]["text"]
    assert rows[0]["state"] == "reference" and rows[6]["state"] == "off"
    assert all(f["state"] == "held" for f in summary["feeds"])
    rows, summary = cover(last=None)                              # the read failed
    assert summary["last_known"] is False and rows[5]["last_at"] is None
    assert rows[5]["state"] == "live"
    assert C.last_heard(None) is None and C.last_heard([]) == {}
    rows, _ = C.ticker_coverage("ZZ", [SourceRow("ZZ", "stocktwits", "zz"),
                                       SourceRow("ZZ", "rss", "https://zz/feed"),
                                       SourceRow("ZZ", "edgar", "0000320193"),
                                       SourceRow("ZZ", "benzinga", "zz")],
                                watched=True, listeners=LISTENERS, states=UP)
    assert [r["state"] for r in rows] == ["listed", "listed", "live", "live"]


def test_the_real_listeners_answer_the_coverage_questions():
    x = XStreamListener(settings=None)
    x.set_targets(Targets(symbols=frozenset({"MRNA"}),
                          x_handles={"moderna_tx": frozenset({"MRNA"})},
                          global_handles=frozenset({"deitaone"})))
    assert x.follows("@Moderna_TX") and x.follows("deitaone") and not x.follows("nobody")
    assert WiresListener().feed_names() == ("prnewswire", "businesswire")
    e = EdgarListener()
    assert e.covers("MRNA") is None                       # SEC's list not read yet
    e._cik_map = {"0001682852": ["MRNA"]}
    assert e.covers("mrna") is True and e.covers("SPY") is False
    e.set_targets(Targets(symbols=frozenset({"ZZ"}), ciks={"ZZ": "123"}))
    assert e.covers("ZZ") is True


async def test_ticker_detail_carries_the_labels_and_never_fails_on_them():
    class Store(FakeStore):
        def __init__(self, sources):
            super().__init__(sources)
            self.last_calls: list = []
            self.fail = False

        async def last_heard(self, ticker, since_day):
            self.last_calls.append((ticker, since_day))
            if self.fail:
                return None
            return [{"platform": "x", "author": "nvidia",
                     "heard_at": datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)}]

    store = Store([SourceRow("NVDA", "x", "nvidia"), SourceRow("NVDA", "ir", "https://nv/ir")])
    xl = FakeListener("x")
    xl.follows = lambda h: h == "nvidia"
    s, _, _ = make(store=store, listeners={"benzinga": FakeListener("benzinga"), "x": xl})
    await s.step()
    d = await s.ticker_detail("NVDA")
    assert [(r["handle"], r["coverage"]["state"]) for r in d["sources"]] == \
        [("nvidia", "live"), ("https://nv/ir", "reference")]
    assert d["sources"][0]["coverage"]["last_at"] == "2026-12-22T15:00:00+00:00"
    assert d["coverage"]["live"] == 1 and d["coverage"]["reference"] == 1
    assert d["coverage"]["listed"] == 0 and d["coverage"]["not_read"] == 0
    assert d["coverage"]["last_known"] is True
    assert [f["key"] for f in d["coverage"]["feeds"]] == ["benzinga", "edgar"]
    assert d["coverage"]["feeds"][1]["state"] == "held"   # no SEC listener in this setup
    assert store.last_calls == [("NVDA", date(2026, 11, 22))]     # 30 days back
    # the deliveries could not be read: labels stay, times are unknown
    store.fail = True
    d = await s.ticker_detail("NVDA")
    assert d["sources"][0]["coverage"] == {"state": "live", "last_at": None,
                                           "text": "Followed on the X stream: every post "
                                                   "is read."}
    assert d["coverage"]["last_known"] is False
    # a broken listener accessor never breaks the page
    xl.follows = lambda h: 1 / 0
    d = await s.ticker_detail("NVDA")
    assert d["sources"][0]["coverage"]["state"] == "live"

    async def boom(ticker, since_day):
        raise RuntimeError("db")
    store.last_heard = boom
    d = await s.ticker_detail("NVDA")
    assert d["coverage"] is None and "coverage" not in d["sources"][0]
    assert d["items"] and d["watched"]
    await s.shutdown()


def test_the_warning_line_counts_what_is_switched_on_but_not_read():
    rows, _ = cover()
    other, _ = C.ticker_coverage("TSLA", [SourceRow("TSLA", "x", "moderna_tx"),
                                          SourceRow("TSLA", "rss", "https://tsla/feed"),
                                          SourceRow("TSLA", "ir", "https://ir.tesla.com")],
                                 watched=True, listeners=LISTENERS, states=UP)
    w = C.fault_warning({"MRNA": rows, "TSLA": other, "NVDA": []})
    # MRNA: GlobeNewswire + the account over the limit (the account waiting for the
    # next rules sync passes by itself: not counted); TSLA: its custom feed. The
    # companies' own pages (2 for MRNA, 1 for TSLA) are reference only: never counted.
    assert w.startswith("3 sources on 2 tickers switched on but NOT read — ")
    assert "rules yet" not in w and "own website" not in w and "Investor-relations" not in w
    assert "1 × Custom RSS feeds are not read by any listener" in w
    assert "1 × This wire refuses automated readers, so it is not read" in w
    assert "1 × Over the limit of 200 X accounts, so it is not followed" in w
    assert w.endswith("Open a ticker to see which.") and "Switched off" not in w
    one = C.fault_warning({"TSLA": other})
    assert one.startswith("1 source on 1 ticker switched on but NOT read — ")
    # everything read (or switched off by hand): no warning
    assert C.fault_warning({"TSLA": other[:1], "X": [{"state": "off", "text": "x"}]}) is None
    assert C.fault_warning({}) is None
    many = C.fault_warning({"A": [{"state": "held", "text": f"reason {i}."} for i in range(6)]})
    assert "and 2 more reasons" in many
    assert C.fault_warning({"A": [{"state": "held", "text": "x", "transient": True}]}) is None
    # a web page added BY HAND can be anybody's and is meant to be read: still a fault
    hand, _ = C.ticker_coverage("NVDA", [SourceRow("NVDA", "web", "https://semianalysis.com",
                                                   origin="manual"),
                                         SourceRow("NVDA", "ir", "https://nv/ir", origin="manual"),
                                         SourceRow("NVDA", "web", "https://nvidia.com/news")],
                                watched=True, listeners=LISTENERS, states=UP)
    assert [r["state"] for r in hand] == ["listed", "reference", "reference"]
    assert hand[0]["text"] == "Web pages are not read by any listener."
    assert C.fault_warning({"NVDA": hand}).startswith("1 source on 1 ticker")
    # the page tells the reference note from a fault by its first words
    assert C.REFERENCE_TEXT.startswith("Kept as") and hand[1]["text"] == C.REFERENCE_TEXT
    assert not any(t.startswith("Kept as") for t in C._UNREAD.values())
    # a ticker whose only unread sources are its own pages raises nothing
    assert C.fault_warning({"TSLA": [other[0], other[2]]}) is None
    assert C.unread_platforms() == ("ir", "rss", "stocktwits", "web")


async def test_the_overview_raises_unread_sources_as_a_warning():
    store = FakeStore([SourceRow("NVDA", "x", "nvidia"), SourceRow("NVDA", "ir", "https://nv/ir"),
                       SourceRow("NVDA", "stocktwits", "nvda"),
                       SourceRow("NVDA", "web", "https://nv", enabled=False),
                       SourceRow("ZZZZ", "ir", "https://zz/ir")])       # not watched
    xl = FakeListener("x")
    xl.follows = lambda h: h == "nvidia"
    s, state, _ = make(store=store, listeners={"benzinga": FakeListener("benzinga"), "x": xl})
    await s.step()
    snap = s.snapshot()
    assert snap["tickers"]["NVDA"]["not_read"] == 1
    w = [x for x in snap["warnings"] if "NOT read" in x]
    # the company's own page is reference only: just the StockTwits row is a fault
    assert w == ["1 source on 1 ticker switched on but NOT read — 1 × StockTwits is not "
                 "read by any listener. Open a ticker to see which."]
    assert snap["unread_platforms"] == ["ir", "rss", "stocktwits", "web"]
    # adding a source nothing reads is said at once; one that will be read is not
    assert s.not_read_reason(SourceRow("NVDA", "rss", "https://nv/feed")) == \
        "Custom RSS feeds are not read by any listener."
    assert s.not_read_reason(SourceRow("NVDA", "ir", "https://nv/ir2", origin="manual")
                             ).startswith("Kept as the company's own website")   # a note
    assert s.not_read_reason(SourceRow("NVDA", "web", "https://nv/news", origin="manual")) == \
        "Web pages are not read by any listener."          # added by hand: a fault
    assert s.not_read_reason(SourceRow("NVDA", "x", "newhandle")) is None   # next refresh
    assert s.not_read_reason(SourceRow("NVDA", "x", "nvidia")) is None
    # a broken listener state never breaks the overview
    s.listener_states = lambda: 1 / 0
    snap = s.snapshot()
    assert snap["tickers"]["NVDA"]["not_read"] == 0 and snap["enabled"] is True
    assert not [x for x in snap["warnings"] if "NOT read" in x]
    await s.shutdown()


async def test_listening_switched_off_is_not_one_fault_per_source():
    from dataclasses import replace
    from tests.path_a.listen.test_service import ON
    store = FakeStore([SourceRow("NVDA", "rss", "https://nv/feed")])
    s, _, _ = make(store=store, settings=replace(ON, enabled=False))
    await s.step()
    snap = s.snapshot()
    assert snap["enabled"] is False
    assert not [x for x in snap["warnings"] if "NOT read" in x]     # the page says "off"
    assert all(t.get("not_read", 0) == 0 for t in snap["tickers"].values())
    await s.shutdown()


def test_adding_a_source_nothing_reads_says_so_at_once(auth_on):
    from tests.path_a.listen.test_api import FakeService, client, OWNER
    svc = FakeService()
    asked = []

    def why(row):
        asked.append((row.ticker, row.platform, row.handle, row.origin))
        return "Web pages are not read by any listener." if row.platform == "web" else None
    svc.not_read_reason = why
    c, _ = client(OWNER, svc)
    r = c.post("/simmer/path-a/listen/sources",
               json={"ticker": "nvda", "platform": "web", "handle": "https://nv.example/news"})
    assert r.status_code == 200 and r.json()["not_read"] == \
        "Web pages are not read by any listener."
    assert asked == [("NVDA", "web", "https://nv.example/news", "manual")]
    r = c.post("/simmer/path-a/listen/sources",
               json={"ticker": "nvda", "platform": "x", "handle": "@Nvidia"})
    assert r.status_code == 200 and r.json()["not_read"] is None
    # a service without the check, or a failing one, still adds the source
    svc.not_read_reason = lambda row: 1 / 0
    r = c.post("/simmer/path-a/listen/sources",
               json={"ticker": "nvda", "platform": "x", "handle": "@Nvidia"})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["not_read"] is None


# ---- review 2026-12-24: wrong labels and flapping ----

def test_a_wire_feed_that_refuses_us_is_not_read_live():
    # MEDIUM 1: the wire listener stays "up" while one feed works
    L = {**LISTENERS, "wires": Wires(prnewswire="ok", businesswire="HTTP 403")}
    rows, summary = cover(listeners=L)
    bw, pr = rows[2], rows[4]
    assert pr["state"] == "live"
    assert bw["state"] == "held" and "transient" not in bw
    assert bw["text"] == "This wire's feed is refusing us (HTTP 403), so it is not read right now."
    assert bw in C.settled_faults(rows)
    # a single timeout passes by itself: shown on the row, not counted
    L = {**LISTENERS, "wires": Wires(prnewswire="ReadTimeout")}
    rows, _ = cover(listeners=L)
    assert rows[4]["state"] == "held" and rows[4]["transient"] is True
    assert "not answering (ReadTimeout)" in rows[4]["text"]
    assert rows[4]["last_at"] == "2026-12-22T13:00:00+00:00"
    assert rows[2]["state"] == "live"                     # not polled yet: no fault
    # the same for a ticker with no wire rows ("Also read for this ticker")
    L = {**LISTENERS, "wires": Wires(businesswire="HTTP 403")}
    _, s2 = cover(rows=[SourceRow("MRNA", "x", "moderna_tx")], listeners=L)
    feeds = {f["name"]: f for f in s2["feeds"]}
    assert feeds["Business Wire"]["state"] == "held" and "HTTP 403" in feeds["Business Wire"]["text"]
    assert feeds["PR Newswire"]["state"] == "live"


def test_an_x_account_followed_for_another_ticker_is_not_read_for_this_one():
    # LOW 1: follows() is true once the account is in the rules for anyone
    rows = [SourceRow("AAA", "x", "shared"), SourceRow("AAA", "x", "waiting"),
            SourceRow("AAA", "x", "mine")]
    L = {**LISTENERS, "x": X("shared", "mine", "waiting")}
    got, _ = C.ticker_coverage(
        "AAA", rows, watched=True, listeners=L, states=UP,
        x_targets={"shared": frozenset({"BBB"}), "mine": frozenset({"AAA", "BBB"})},
        pending=[("AAA", "waiting")])
    assert got[0]["state"] == "held" and got[0]["text"] == C.NOT_IN_RULES
    assert got[1]["state"] == "held" and got[1]["text"].startswith("Waiting for its X account check")
    assert got[0]["transient"] and got[1]["transient"]
    assert got[2]["state"] == "live"
    # a stale-ok account being re-checked is followed meanwhile: still live
    got, _ = C.ticker_coverage("AAA", rows[2:], watched=True, listeners=L, states=UP,
                               x_targets={"mine": frozenset({"AAA"})}, pending=[("AAA", "mine")])
    assert got[0]["state"] == "live"


def test_x_rules_that_did_not_all_take_are_said_on_the_row():
    x = X("moderna_tx")
    x.rule_problems = ["rule too long"]
    rows, _ = cover(listeners={**LISTENERS, "x": x})
    assert rows[5]["state"] == "live" and "did not accept every stream rule" in rows[5]["text"]
    x.rule_problems = []
    rows, _ = cover(listeners={**LISTENERS, "x": x})
    assert rows[5]["text"] == "Followed on the X stream: every post is read."


def test_an_account_the_automatic_check_switched_off_says_why():
    rows = [SourceRow("ARM", "x", "arm", enabled=False,
                      note="[x:no 2026-12-22 name/bio doesn't name ARM Holdings PLC] source map"),
            SourceRow("ARM", "x", "byhand", enabled=False, note="[x:ok 2026-12-22 fine]"),
            SourceRow("ARM", "x", "blank", enabled=False, note="[x:no 2026-12-22]"),
            SourceRow("ARM", "ir", "https://arm/ir", enabled=False, note="[x:no 2026-12-22 x]")]
    got, summary = C.ticker_coverage("ARM", rows, watched=True, listeners=LISTENERS, states=UP)
    assert got[0]["state"] == "rejected" and got[0]["text"] == (
        "Switched off by the automatic X account check: name/bio doesn't name ARM Holdings "
        "PLC. Switch it on to follow it anyway.")
    assert got[1] == {"state": "off", "text": "Switched off by hand.", "last_at": None}
    assert got[2]["state"] == "rejected" and "it did not pass" in got[2]["text"]
    assert got[3]["state"] == "off"                       # only X rows are checked
    assert summary["rejected"] == 2 and summary["off"] == 2 and summary["not_read"] == 0
    assert C.settled_faults(got) == [] and C.fault_warning({"ARM": got}) is None


async def test_a_desk_added_ticker_is_read_and_a_reconnect_does_not_flap_the_warning():
    # MEDIUM 2: on-demand tickers are in the targets; LOW 2: "down" for a reconnect
    store = FakeStore([SourceRow("NVDA", "x", "nvidia"), SourceRow("AMD", "x", "amd"),
                       SourceRow("AMD", "rss", "https://amd/feed")])
    xl = FakeListener("x")
    xl.follows = lambda h: True
    xl.health = lambda: {"state": xl.state}
    xl.state = "up"
    s, _, _ = make(store=store, listeners={"benzinga": FakeListener("benzinga"), "x": xl})
    await s.step()
    s.on_demand["AMD"] = "Advanced Micro Devices"
    s.push_targets()
    d = await s.ticker_detail("AMD")
    assert [r["coverage"]["state"] for r in d["sources"]] == ["live", "listed"]
    snap = s.snapshot()
    assert snap["tickers"]["AMD"]["not_read"] == 1 and snap["tickers"]["AMD"]["on_demand"]
    assert snap["tickers"]["NVDA"]["not_read"] == 0
    before = [w for w in snap["warnings"] if "NOT read" in w]
    assert before and before[0].startswith("1 source on 1 ticker")
    xl.state = "down"                                     # a reconnect
    snap = s.snapshot()
    assert [w for w in snap["warnings"] if "NOT read" in w] == before
    assert snap["tickers"]["NVDA"]["not_read"] == 0
    d = await s.ticker_detail("NVDA")                     # the row still says why
    assert d["sources"][0]["coverage"]["state"] == "held"
    assert "is down right now" in d["sources"][0]["coverage"]["text"]
    assert s.not_read_reason(SourceRow("NVDA", "x", "newhandle")) is None
    await s.shutdown()


# ---- a GitHub organisation is read by the repo watch (FL-1)

def test_a_github_source_is_read_by_the_repo_watch_whatever_the_ticker_state():
    row = SourceRow("*", "github", "anthropics")
    last = {("github", "anthropics"): "2026-12-27T20:00:00+00:00"}
    got = C.source_coverage(row, watched=False, listeners={}, states={"repos": "up"}, last=last)
    assert got["state"] == "live" and "repo watch" in got["text"]
    assert got["last_at"] == "2026-12-27T20:00:00+00:00"
    # the watch is switched off / failing / not built: switched on and not read — said so
    for states, word in (({"repos": "off"}, "is switched off"), ({"repos": "down"}, "is down"),
                         ({}, "is not running")):
        got = C.source_coverage(row, watched=False, listeners={}, states=states)
        assert got["state"] == "held" and got["text"].startswith("The repo watch") and word in got["text"]
    off = SourceRow("*", "github", "anthropics", enabled=False)
    assert C.source_coverage(off, watched=False, listeners={}, states={"repos": "up"})["state"] == "off"
