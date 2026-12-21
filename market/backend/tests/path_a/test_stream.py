"""Path A stream client (app/path_a/stream.py) — scripted fake WebSocket, no network."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from app.path_a import stream as S
from app.path_a.stream import (Quote, SessionConflict, StreamAuthError, StreamConfig,
                               StreamError, StreamFatal, TradierStream, parse_quote,
                               parse_timesale, parse_trade, parse_ts_ms, resolve_stream_token,
                               split_messages, tradier_session_factory)
from app.path_a.tape import ET

MS = 1_765_290_600_000            # 2025-12-09 09:30:00 ET (epoch ms)
HANG = object()                   # the fake socket waits forever on this item


# ------------------------------------------------------------------ fakes

class FakeWS:
    def __init__(self, script):
        self.script = list(script)
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        if not self.script:
            await asyncio.sleep(3600)
        item = self.script.pop(0)
        if item is HANG:
            await asyncio.sleep(3600)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item()
        return item

    async def close(self):
        self.closed = True


class Harness:
    """Scripted sessions + sockets + recorded sleeps."""

    def __init__(self, sessions, sockets, *, may_act=True, cfg=None, is_active=None,
                 clock=None, settings="ok", on_fatal=None):
        if settings == "ok":
            settings = _settings()
        self.sessions = list(sessions)
        self.sockets = list(sockets)
        self.opened: list[FakeWS] = []
        self.sleeps: list[float] = []
        self.faults: list = []
        self.session_calls = 0
        self.may = may_act
        self.fatal_msgs: list[str] = []
        self.trades: list = []
        self.quotes: list = []
        cfg = cfg or StreamConfig(recv_poll_s=0.01)
        self.s = TradierStream(
            settings=settings, may_act=lambda: self.may if not callable(self.may) else self.may(),
            session_factory=self._session, connector=self._connect, config=cfg,
            is_active=is_active or (lambda now: True),
            now=lambda: datetime(2025, 12, 9, 15, 0, tzinfo=timezone.utc),
            clock=clock or (lambda: 0.0), sleep=self._sleep, rng=lambda: 0.0,
            on_fatal=on_fatal or self.fatal_msgs.append)

    async def _session(self):
        self.session_calls += 1
        if not self.sessions:
            await asyncio.sleep(3600)
        x = self.sessions.pop(0)
        if isinstance(x, BaseException):
            raise x
        return x

    async def _connect(self, url):
        assert url == S.WS_URL
        if not self.sockets:
            ws = FakeWS([HANG])
        else:
            ws = self.sockets.pop(0)
        self.opened.append(ws)
        return ws

    async def _sleep(self, d):
        self.sleeps.append(d)
        self.faults.append(self.s.fault)
        await asyncio.sleep(0)


async def until(cond, timeout=2.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


def ts_msg(sym="AAPL", last="190.5", size="100", ms=MS, **kw):
    m = {"type": "timesale", "symbol": sym, "exch": "Q", "bid": "190.49", "ask": "190.51",
         "last": last, "size": size, "date": str(ms), "seq": 1, "flag": "",
         "cancel": False, "correction": False, "session": "normal"}
    m.update(kw)
    return json.dumps(m)


def q_msg(sym="AAPL", bid=190.4, ask=190.6, ms=MS):
    return json.dumps({"type": "quote", "symbol": sym, "bid": bid, "bidsz": 3, "bidexch": "Q",
                       "biddate": str(ms), "ask": ask, "asksz": 5, "askexch": "Z",
                       "askdate": str(ms + 5)})


# ------------------------------------------------------------------ parsing

def test_parse_ts_ms_is_et_and_tz_aware():
    t = parse_ts_ms(str(MS))
    assert t.tzinfo is not None and t.utcoffset() == ET.utcoffset(t)
    assert (t.hour, t.minute) == (9, 30)
    assert parse_ts_ms(None) is None and parse_ts_ms("x") is None and parse_ts_ms(0) is None
    assert parse_ts_ms("nan") is None and parse_ts_ms(-5) is None


def test_parse_timesale_string_numbers_and_nbbo():
    t = parse_timesale(json.loads(ts_msg()))
    assert (t.price, t.size, t.bid, t.ask) == (190.5, 100, 190.49, 190.51)


@pytest.mark.parametrize("over", [
    {"cancel": True}, {"cancel": "true"}, {"correction": "TRUE"}, {"size": "0"},
    {"size": None}, {"last": "-1"}, {"last": "abc"}, {"date": None}, {"date": "0"},
    {"last": "NaN"}, {"last": "inf"},
])
def test_parse_timesale_rejects_bad_prints(over):
    m = json.loads(ts_msg())
    m.update(over)
    assert parse_timesale(m) is None


def test_parse_timesale_missing_or_zero_quote_sides_are_none():
    m = json.loads(ts_msg(bid="0", ask=None))
    t = parse_timesale(m)
    assert t.bid is None and t.ask is None


def test_parse_quote_edge_cases():
    q = parse_quote(json.loads(q_msg()))
    assert (q.symbol, q.bid, q.ask, q.bid_size, q.ask_size) == ("AAPL", 190.4, 190.6, 3, 5)
    assert q.ts == parse_ts_ms(MS + 5)                       # the later of the two dates
    only_bid = {"type": "quote", "symbol": "aapl", "bid": "1.5", "biddate": str(MS)}
    assert parse_quote(only_bid).ask is None and parse_quote(only_bid).symbol == "AAPL"
    assert parse_quote({"type": "quote", "symbol": "AAPL", "bid": 1, "ask": 2}) is None  # no date
    assert parse_quote({"type": "quote", "symbol": "AAPL", "bid": 0, "ask": None,
                        "biddate": str(MS)}) is None
    assert parse_quote({"type": "quote", "bid": 1, "biddate": str(MS)}) is None


def test_parse_trade_uses_latest_quote_and_drops_size_zero():
    q = Quote("AAPL", parse_ts_ms(MS), 10.0, 10.2)
    m = {"type": "trade", "symbol": "AAPL", "price": "10.1", "size": "50", "date": str(MS),
         "last": "10.1", "cvol": "1"}
    t = parse_trade(m, q)
    assert (t.price, t.size, t.bid, t.ask) == (10.1, 50, 10.0, 10.2)
    assert parse_trade(m).bid is None
    assert parse_trade({**m, "size": "0"}, q) is None        # frozen extended-hours 'trade'
    assert parse_trade({**m, "price": None}, q).price == 10.1  # falls back to 'last'


def test_split_messages_lines_bytes_and_junk():
    raw = (ts_msg() + "\n\n" + "not json\n" + "[1,2]\n" + q_msg() + "\n").encode()
    msgs, bad = split_messages(raw)
    assert [m["type"] for m in msgs] == ["timesale", "quote"] and bad == 2


def test_classify_error():
    assert isinstance(S.classify_error("Too many sessions requested"), SessionConflict)
    assert isinstance(S.classify_error("session replaced by a newer connection"), SessionConflict)
    assert isinstance(S.classify_error("Maximum number of streaming sessions reached"),
                      SessionConflict)
    e = S.classify_error("Invalid session id")
    assert isinstance(e, S.SessionExpired) and not isinstance(e, SessionConflict)
    e = S.classify_error("internal error")
    assert type(e) is StreamError


# ------------------------------------------------------------------ token

def _settings(**kw):
    base = dict(path_a_tradier_stream_token="PA-TOKEN", tradier_token="MAIN",
                tradier_token_sandbox="SBX", active_tradier_token="MAIN",
                path_a_stream_separate_account=True)
    base.update(kw)
    return SimpleNamespace(**base)


def test_token_rules_never_echo_the_token():
    assert resolve_stream_token(_settings()) == "PA-TOKEN"
    for bad in (_settings(path_a_tradier_stream_token=""),
                SimpleNamespace(tradier_token="MAIN", path_a_stream_separate_account=True),
                _settings(path_a_tradier_stream_token="MAIN"),
                _settings(path_a_tradier_stream_token=" SBX "),
                _settings(active_tradier_token="PA-TOKEN", tradier_token="X")):
        with pytest.raises(StreamFatal) as ei:
            resolve_stream_token(bad)
        assert "MAIN" not in str(ei.value) and "SBX" not in str(ei.value)
        assert "PA-TOKEN" not in str(ei.value)


@pytest.mark.parametrize("ack", [False, None, "true", 1, "yes"])
def test_separate_account_acknowledgement_must_be_true(ack):
    st = _settings(path_a_stream_separate_account=ack)
    with pytest.raises(StreamFatal) as ei:
        resolve_stream_token(st)
    msg = str(ei.value)
    assert "separate Tradier user" in msg and "Reflex" in msg
    assert "PA-TOKEN" not in msg
    no_ack = SimpleNamespace(path_a_tradier_stream_token="PA-TOKEN", tradier_token="MAIN")
    with pytest.raises(StreamFatal, match="separate Tradier user"):
        resolve_stream_token(no_ack)                         # field absent = False
    with pytest.raises(StreamFatal):
        resolve_stream_token(None)


async def test_start_refuses_without_the_separate_account_acknowledgement():
    h = Harness(["sid"], [FakeWS([])],
                settings=_settings(path_a_stream_separate_account=False))
    h.s.set_symbols(["AAPL"])
    with pytest.raises(StreamFatal, match="separate Tradier user"):
        await h.s.start()
    hl = h.s.health()
    assert hl["fatal"] and "separate Tradier user" in hl["fault"]
    assert h.session_calls == 0 and h.opened == [] and len(h.fatal_msgs) == 1


async def test_start_refuses_without_settings_even_with_injected_factory():
    h = Harness(["sid"], [FakeWS([])], settings=None)
    h.s.set_symbols(["AAPL"])
    with pytest.raises(StreamFatal):
        await h.s.start()
    assert h.session_calls == 0 and h.s.fatal


async def test_start_refuses_shared_token_loudly_without_connecting():
    h = Harness(["sid"], [FakeWS([])], settings=_settings(path_a_tradier_stream_token="MAIN"))
    h.s.set_symbols(["AAPL"])
    with pytest.raises(StreamFatal):
        await h.s.start()
    assert h.s.health()["fatal"] and h.s.health()["fault"]
    assert h.session_calls == 0 and h.opened == [] and len(h.fatal_msgs) == 1
    assert await h.s.start() is False                        # stays down


async def test_start_requires_the_lease():
    h = Harness(["sid"], [FakeWS([])], may_act=False, settings=_settings())
    h.s.set_symbols(["AAPL"])
    assert await h.s.start() is False
    assert not h.s.running and h.session_calls == 0
    assert h.s.health()["stopped_reason"] == "lease"


def test_nothing_runs_at_construction():
    s = TradierStream(may_act=lambda: True)
    assert not s.running and s.health()["connected"] is False


# ------------------------------------------------------------------ session factory (httpx mock)

async def test_session_factory_shapes():
    seen = {}

    def handler(req: httpx.Request):
        seen["auth"] = req.headers.get("authorization")
        seen["method"] = req.method
        return httpx.Response(200, json={"stream": {"url": "x", "sessionid": "abc"}})
    f = tradier_session_factory("TOK", transport=httpx.MockTransport(handler))
    assert await f() == "abc"
    assert seen == {"auth": "Bearer TOK", "method": "POST"}


@pytest.mark.parametrize("status,body,exc", [
    (401, "unauthorized", StreamAuthError),
    (403, "forbidden", StreamAuthError),
    (400, '{"errors":{"error":"Too many sessions requested"}}', SessionConflict),
    (500, "oops", StreamError),
    (200, '{"stream":{}}', StreamError),
    (200, "not json", StreamError),
])
async def test_session_factory_errors(status, body, exc):
    f = tradier_session_factory("SECRET-TOK", transport=httpx.MockTransport(
        lambda req: httpx.Response(status, text=body)))
    with pytest.raises(exc) as ei:
        await f()
    assert "SECRET-TOK" not in str(ei.value)


# ------------------------------------------------------------------ the client

async def test_subscribe_and_per_symbol_dispatch():
    ws = FakeWS([ts_msg() + "\n" + q_msg(), ts_msg(sym="MSFT"), ts_msg(sym="ZZZ"), HANG])
    h = Harness(["sid-1"], [ws])
    got_a, got_all, quotes = [], [], []
    h.s.on("aapl", on_trade=lambda s, t: got_a.append(t))
    h.s.on("*", on_trade=lambda s, t: got_all.append(s), on_quote=lambda s, q: quotes.append(q))

    async def async_cb(sym, t):
        await asyncio.sleep(0)
        h.trades.append(sym)
    h.s.on("MSFT", on_trade=async_cb)
    h.s.set_symbols(["msft", "AAPL", "aapl"])
    assert await h.s.start()
    await until(lambda: len(got_all) == 2)
    assert ws.sent[0] == {"symbols": ["AAPL", "MSFT"], "sessionid": "sid-1",
                          "filter": ["timesale", "quote"], "linebreak": True, "validOnly": True}
    assert [t.price for t in got_a] == [190.5] and got_all == ["AAPL", "MSFT"]
    assert h.trades == ["MSFT"] and quotes[0].bid == 190.4
    assert h.s.latest_quote("aapl").ask == 190.6
    hl = h.s.health()
    assert hl["connected"] and hl["fault"] is None and hl["trades"] == 2 and hl["quotes"] == 1
    assert hl["last_msg_at"] is not None
    json.dumps(hl)                                           # JSON-safe
    await h.s.stop()
    assert ws.closed and not h.s.running


async def test_trade_source_trade_attaches_latest_quote_and_ignores_timesale():
    tr = json.dumps({"type": "trade", "symbol": "AAPL", "price": "190.55", "size": "10",
                     "date": str(MS + 10), "last": "190.55"})
    ws = FakeWS([q_msg(), tr, ts_msg(), HANG])
    h = Harness(["sid"], [ws], cfg=StreamConfig(recv_poll_s=0.01, trade_source="trade",
                                                filters=("trade", "quote")))
    out = []
    h.s.on("*", on_trade=lambda s, t: out.append(t))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: h.s.stats.data_msgs >= 3)
    assert len(out) == 1 and (out[0].bid, out[0].ask) == (190.4, 190.6)
    await h.s.stop()


async def test_callback_exception_is_counted_not_fatal():
    ws = FakeWS([ts_msg(), ts_msg(), HANG])
    h = Harness(["sid"], [ws])
    ok = []
    h.s.on("AAPL", on_trade=lambda s, t: 1 / 0)
    h.s.on("AAPL", on_trade=lambda s, t: ok.append(t))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: len(ok) == 2)
    assert h.s.health()["callback_errors"] == 2 and h.s.connected
    await h.s.stop()


async def test_resubscribe_on_symbol_change_and_close_on_empty():
    ws = FakeWS([HANG])
    h = Harness(["sid-1", "sid-2"], [ws, FakeWS([HANG])])
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: len(ws.sent) == 1)
    assert h.s.set_symbols(["AAPL"]) is False                # idempotent
    assert h.s.set_symbols(["AAPL", "NVDA"]) is True
    await until(lambda: len(ws.sent) == 2)
    assert ws.sent[1]["symbols"] == ["AAPL", "NVDA"] and ws.sent[1]["sessionid"] == "sid-1"
    h.s.set_symbols([])
    await until(lambda: ws.closed)
    assert not h.s.connected and h.session_calls == 1        # waits for symbols, no reconnect
    h.s.set_symbols(["TSLA"])
    await until(lambda: len(h.opened) == 2 and h.opened[1].sent)
    assert h.opened[1].sent[0]["symbols"] == ["TSLA"] and h.opened[1].sent[0]["sessionid"] == "sid-2"
    await h.s.stop()


async def test_unsubscribed_symbol_trailing_after_resub_is_dropped():
    ws = FakeWS([ts_msg(sym="OLD"), ts_msg(sym="NEW"), HANG])
    h = Harness(["sid"], [ws])
    out = []
    h.s.on("*", on_trade=lambda s, t: out.append(s))
    h.s.set_symbols(["NEW"])
    await h.s.start()
    await until(lambda: out)
    assert out == ["NEW"]
    await h.s.stop()


async def test_disconnect_reconnects_with_new_session_and_capped_backoff():
    ticks = iter(range(0, 10 ** 6, 100))                     # every clock read: +100 s
    socks = [FakeWS([ConnectionError("reset")]) for _ in range(6)] + [FakeWS([ts_msg(), HANG])]
    h = Harness([f"sid-{i}" for i in range(10)], socks,
                cfg=StreamConfig(recv_poll_s=0.01, backoff_base_s=1, backoff_cap_s=8,
                                 jitter=0.5, quick_drop_s=1, fault_after_failures=3),
                clock=lambda: float(next(ticks)))
    got = []
    h.s.on("*", on_trade=lambda s, t: got.append(t))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: got)
    assert h.session_calls == 7 and len(h.opened) == 7       # a fresh session per connect
    assert [o.sent[0]["sessionid"] for o in h.opened] == [f"sid-{i}" for i in range(7)]
    assert h.sleeps == [1, 2, 4, 8, 8, 8]                    # rng=0 → no jitter; ceiling 8
    hl = h.s.health()
    assert hl["reconnects"] == 6 and hl["fault"] is None and hl["connected"]
    assert "reset" in hl["last_error"] and not hl["fatal"]
    await h.s.stop()


async def test_fault_only_after_repeated_failures():
    h = Harness([StreamError("502"), StreamError("502"), StreamError("502")], [],
                cfg=StreamConfig(recv_poll_s=0.01, fault_after_failures=3))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: len(h.sleeps) >= 3)
    assert h.faults[:2] == [None, None]                       # one or two drops: not a fault
    assert "3 failed connections" in h.faults[2]
    await h.s.stop()


def test_backoff_has_a_ceiling_with_any_jitter():
    s = TradierStream(may_act=lambda: True, config=StreamConfig(backoff_cap_s=60), rng=lambda: 0.999)
    for a in range(0, 200):
        assert 0 <= s.backoff_delay(a) <= 60
    s2 = TradierStream(may_act=lambda: True, config=StreamConfig(backoff_cap_s=60, jitter=0.5),
                       rng=lambda: 1.0)
    assert s2.backoff_delay(100) == 30.0


async def test_session_expired_on_socket_reconnects_at_once():
    ws1 = FakeWS([json.dumps({"error": "Session expired"})])
    ws2 = FakeWS([ts_msg(), HANG])
    h = Harness(["sid-1", "sid-2"], [ws1, ws2])
    got = []
    h.s.on("*", on_trade=lambda s, t: got.append(t))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: got)
    assert h.sleeps == [] and ws2.sent[0]["sessionid"] == "sid-2"
    assert h.s.health()["session_conflicts"] == 0
    await h.s.stop()


async def test_too_many_sessions_stops_after_n_without_flapping():
    conflicts = [SessionConflict("Too many sessions") for _ in range(10)]
    h = Harness(conflicts, [], cfg=StreamConfig(recv_poll_s=0.01, max_session_conflicts=3))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await h.s.wait()
    hl = h.s.health()
    assert hl["fatal"] and hl["session_conflicts"] == 3 and not hl["running"]
    assert h.session_calls == 3                               # stopped, no 4th try
    assert len(h.fatal_msgs) == 1 and "session conflicts" in hl["fault"]
    assert hl["stopped_reason"] == "fatal"
    assert await h.s.start() is False                        # never restarts by itself


def test_defaults_stop_at_the_first_conflict():
    cfg = StreamConfig()
    assert cfg.max_session_conflicts == 1 and cfg.max_quick_drops == 3


async def test_first_too_many_sessions_is_fatal_by_default():
    h = Harness([SessionConflict("Too many sessions") for _ in range(5)], [],
                cfg=StreamConfig(recv_poll_s=0.01))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await h.s.wait()
    hl = h.s.health()
    assert hl["fatal"] and hl["session_conflicts"] == 1 and h.session_calls == 1
    assert h.sleeps == [] and len(h.fatal_msgs) == 1        # no retry, no backoff


async def test_first_replaced_error_on_the_socket_is_fatal_by_default():
    socks = [FakeWS([ts_msg(), json.dumps({"error": "Session replaced"})]),
             FakeWS([HANG])]
    h = Harness(["s1", "s2"], socks, cfg=StreamConfig(recv_poll_s=0.01))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await h.s.wait()
    assert h.s.fatal and len(h.opened) == 1 and h.session_calls == 1 and h.opened[0].closed


async def test_quick_drops_decide_once_then_stop_by_default():
    socks = [FakeWS([None]) for _ in range(10)]
    h = Harness([f"s{i}" for i in range(10)], socks, cfg=StreamConfig(recv_poll_s=0.01))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await h.s.wait()
    assert h.s.fatal and len(h.opened) == 3                 # 3 quick drops = 1 conflict = stop
    assert "quick drops" in h.s.health()["fault"]


async def test_too_many_sessions_error_on_the_socket():
    socks = [FakeWS([json.dumps({"error": "Too many sessions requested"})]) for _ in range(5)]
    h = Harness([f"s{i}" for i in range(5)], socks,
                cfg=StreamConfig(recv_poll_s=0.01, max_session_conflicts=2))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await h.s.wait()
    assert h.s.fatal and len(h.opened) == 2 and all(o.closed for o in h.opened)


async def test_quick_drops_count_as_a_session_conflict():
    socks = [FakeWS([None]) for _ in range(20)]               # server closes at once, no data
    h = Harness([f"s{i}" for i in range(20)], socks,
                cfg=StreamConfig(recv_poll_s=0.01, max_quick_drops=2, max_session_conflicts=2,
                                 quick_drop_s=10))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await h.s.wait()
    assert h.s.fatal and len(h.opened) == 4
    assert "quick drops" in h.s.health()["fault"]


async def test_data_resets_quick_drop_count():
    socks = [FakeWS([None]), FakeWS([ts_msg(), None]), FakeWS([None]), FakeWS([HANG])]
    h = Harness([f"s{i}" for i in range(4)], socks,
                cfg=StreamConfig(recv_poll_s=0.01, max_quick_drops=2, max_session_conflicts=1))
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: len(h.opened) == 4)
    assert not h.s.fatal and h.s.stats.quick_drops == 1
    await h.s.stop()


async def test_auth_refusal_is_fatal_at_once():
    h = Harness([StreamAuthError("session POST refused (HTTP 401)")], [])
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await h.s.wait()
    assert h.s.fatal and h.session_calls == 1 and h.sleeps == []


async def test_idle_socket_reconnects_only_while_market_active():
    t = {"v": 0.0}

    def clock():
        t["v"] += 1.0
        return t["v"]
    active = {"on": False}
    h = Harness(["s1", "s2"], [FakeWS([HANG]), FakeWS([HANG])],
                cfg=StreamConfig(recv_poll_s=0.01, idle_timeout_s=30), clock=clock,
                is_active=lambda now: active["on"])
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: t["v"] > 100)
    assert len(h.opened) == 1                                 # closed market: quiet is fine
    active["on"] = True
    await until(lambda: len(h.opened) == 2)
    assert "no message" in h.s.health()["last_error"]
    await h.s.stop()


async def test_lease_lost_stops_the_stream():
    lease = {"on": True}
    ws = FakeWS([ts_msg(), HANG])
    h = Harness(["s1"], [ws], may_act=lambda: lease["on"])
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: h.s.stats.trades == 1)
    lease["on"] = False
    await h.s.wait()
    assert ws.closed and not h.s.running
    hl = h.s.health()
    assert hl["stopped_reason"] == "lease" and not hl["fatal"] and hl["fault"] is None


async def test_stop_is_clean_while_waiting_for_a_session():
    h = Harness([], [])                                       # session call hangs
    h.s.set_symbols(["AAPL"])
    await h.s.start()
    await until(lambda: h.session_calls == 1)
    await h.s.stop()
    assert not h.s.running and h.s.health()["stopped_reason"] == "stopped"
