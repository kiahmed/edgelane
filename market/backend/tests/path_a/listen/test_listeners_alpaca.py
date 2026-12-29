"""Alpaca (Benzinga) news websocket listener."""
from __future__ import annotations

import json

from app.path_a.listen.listeners.alpaca_news import (AlpacaNewsListener, parse_frames,
                                                     parse_news)
from app.path_a.listen.models import Targets

from tests.path_a.listen._fakes import T0, Clock, Collector, Sleeps, run_until_cancelled, settings


def news(i, syms, headline="Astera Labs wins hyperscaler deal", **kw):
    return {"T": "n", "id": i, "headline": headline, "summary": "SECRET SUMMARY",
            "content": "<p>SECRET BODY</p>", "author": "Benzinga Newsdesk",
            "created_at": "2026-12-22T14:59:30Z", "updated_at": "2026-12-22T14:59:30Z",
            "url": "https://www.benzinga.com/x", "symbols": syms, "source": "benzinga", **kw}


class FakeWS:
    def __init__(self, frames, end_exc=ConnectionError("closed")):
        self.frames = list(frames)
        self.sent: list[dict] = []
        self.end_exc = end_exc
        self.closed = False

    async def send(self, m):
        self.sent.append(json.loads(m))

    async def recv(self):
        if self.frames:
            return json.dumps(self.frames.pop(0))
        raise self.end_exc

    async def close(self):
        self.closed = True


HANDSHAKE = [[{"T": "success", "msg": "connected"}], [{"T": "success", "msg": "authenticated"}],
             [{"T": "subscription", "news": ["*"]}]]


def make(frames_per_conn, **kw):
    conns = [FakeWS(f) for f in frames_per_conn]
    calls = []

    async def connect(url):
        calls.append(url)
        return conns[min(len(calls) - 1, len(conns) - 1)]
    s = settings(alpaca_key_id="k", alpaca_secret_key="s")
    sl = Sleeps(**kw)
    lst = AlpacaNewsListener(s, connect=connect, sleep=sl, clock=Clock())
    sl.listener = lst
    lst.set_targets(Targets(symbols=frozenset({"ALAB", "KLAC"})))
    return lst, conns, calls, sl


def test_parse_news_filters_and_drops_bodies():
    it = parse_news(news(1, ["ALAB", "NVDA"]), frozenset({"ALAB"}), T0)
    assert it.platform == "benzinga" and it.item_key == "bz-1"
    assert it.symbols == ("ALAB",)
    assert it.published_at.isoformat() == "2026-12-22T14:59:30+00:00"
    blob = repr(it)
    assert "SECRET" not in blob
    assert it.meta["n_symbols"] == 2
    assert parse_news(news(2, ["NVDA"]), frozenset({"ALAB"}), T0) is None
    assert parse_news({"T": "q"}, frozenset({"ALAB"}), T0) is None
    assert parse_news(news(3, ["ALAB"], headline="  "), frozenset({"ALAB"}), T0) is None


def test_parse_frames_tolerates_junk():
    assert parse_frames("not json") == []
    assert parse_frames(b'[{"T":"n"}]') == [{"T": "n"}]
    assert parse_frames('{"T":"x"}') == [{"T": "x"}]


async def test_run_handshake_emits_watched_dedupes_updates_and_reconnects():
    frames = HANDSHAKE + [[news(10, ["ALAB"]), news(11, ["NVDA"])],
                          [news(10, ["ALAB"], headline="updated")],     # same id: update
                          [news(12, ["KLAC"])]]
    lst, conns, calls, sl = make([frames], stop_after=1)
    out = Collector()
    await run_until_cancelled(lst, out)
    assert [i.item_key for i in out.items] == ["bz-10", "bz-12"]
    assert conns[0].sent[0] == {"action": "auth", "key": "k", "secret": "s"}
    assert conns[0].sent[1] == {"action": "subscribe", "news": ["*"]}
    assert conns[0].closed
    assert sl.calls == [1.0]                      # connection dropped → quick retry
    assert sl.states[0][0] == "down"
    h = lst.health()
    assert h["items_today"] == 2 and "k" not in h["detail"]


async def test_set_targets_never_resubscribes():
    frames = HANDSHAKE + [[news(20, ["MSFT"])]]
    lst, conns, _, _ = make([frames], stop_after=1)
    lst.set_targets(Targets(symbols=frozenset({"MSFT"})))
    out = Collector()
    await run_until_cancelled(lst, out)
    assert [i.symbols for i in out.items] == [("MSFT",)]
    assert len([m for m in conns[0].sent if m["action"] == "subscribe"]) == 1


async def test_a_key_the_provider_refuses_is_key_rejected_never_no_key():
    """2026-12-29: Alpaca refused a configured key and the page said "no API key
    configured" — a different fault, with a different fix."""
    frames = [HANDSHAKE[0], [{"T": "error", "code": 402, "msg": "auth failed"}]]
    lst, _, _, sl = make([frames], stop_after=1)
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [300.0]
    assert sl.states[0][0] == "key_rejected"
    assert "rejected the key" in sl.states[0][1] and "402" in sl.states[0][1]


async def test_a_sign_in_that_did_not_complete_is_retried_and_says_nothing_about_the_key():
    """Review 2026-12-29: 404 "auth timeout" and 401 "not authenticated" were shown as a
    refused key — in red, telling the owner to replace a key that may be fine."""
    for code, msg in ((404, "auth timeout"), (401, "not authenticated")):
        frames = [HANDSHAKE[0], [{"T": "error", "code": code, "msg": msg}]]
        lst, _, _, sl = make([frames, frames], stop_after=2)
        await run_until_cancelled(lst, Collector())
        assert [s for s, _ in sl.states] == ["down", "down"]
        assert f"sign-in did not complete ({code} {msg})" in sl.states[0][1]
        assert "key" not in sl.states[0][1].lower()
        assert sl.calls == [1.0, 2.0]                               # the normal backoff, not 300 s


async def test_connection_limit_is_down_with_five_minute_backoff():
    frames = [HANDSHAKE[0], [{"T": "error", "code": 406, "msg": "connection limit exceeded"}]]
    lst, _, _, sl = make([frames], stop_after=1)
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [300.0]
    assert sl.states[0][0] == "down" and "limit" in sl.states[0][1]


async def test_missing_keys_idles_without_connecting():
    calls = []

    async def connect(url):
        calls.append(url)
        raise AssertionError("must not connect")
    sl = Sleeps(stop_after=2)
    lst = AlpacaNewsListener(settings(), connect=connect, sleep=sl, clock=Clock())
    sl.listener = lst
    await run_until_cancelled(lst, Collector())
    assert calls == [] and sl.calls == [300.0, 300.0]
    assert sl.states[0][0] == "no_key"


async def test_connect_errors_back_off_exponentially_capped():
    async def connect(url):
        raise OSError("refused")
    sl = Sleeps(stop_after=8)
    lst = AlpacaNewsListener(settings(alpaca_key_id="k", alpaca_secret_key="s"),
                             connect=connect, sleep=sl, clock=Clock())
    sl.listener = lst
    await run_until_cancelled(lst, Collector())
    assert sl.calls == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
    assert lst.health()["errors"] == 8


async def test_down_then_up_again():
    good = HANDSHAKE + [[news(30, ["ALAB"])]]
    seq = [OSError("x"), good]
    conns = []

    async def connect(url):
        n = seq.pop(0)
        if isinstance(n, Exception):
            raise n
        ws = FakeWS(n)
        conns.append(ws)
        return ws
    sl = Sleeps(stop_after=2)
    lst = AlpacaNewsListener(settings(alpaca_key_id="k", alpaca_secret_key="s"),
                             connect=connect, sleep=sl, clock=Clock())
    sl.listener = lst
    lst.set_targets(Targets(symbols=frozenset({"ALAB"})))
    out = Collector()
    await run_until_cancelled(lst, out)
    assert sl.states[0][0] == "down"
    assert [i.item_key for i in out.items] == ["bz-30"]
    assert lst.health()["connected_at"] is not None


async def test_emit_failure_does_not_kill_listener():
    frames = HANDSHAKE + [[news(40, ["ALAB"]), news(41, ["ALAB"])]]
    lst, _, _, _ = make([frames], stop_after=1)
    got = []

    async def emit(item):
        got.append(item.item_key)
        raise RuntimeError("boom")
    await run_until_cancelled(lst, emit)
    assert got == ["bz-40", "bz-41"]
