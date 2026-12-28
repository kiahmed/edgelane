"""The News tab's decision path, reason sentence, price chart and pills (spec §18.15):
every step state, our own words only (no step reasons, no third-party text), the
chart from cached bars with its follow-up fallback, and the route wiring."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.path_a.contracts import Bar
from app.path_a.listen import public_api
from app.path_a.listen import public_path as pp
from app.path_a.listen.models import SourceRow

DAY = date(2026, 12, 22)
NOW = datetime(2026, 12, 22, 17, 30, tzinfo=timezone.utc)          # 12:30 ET
HEARD = "2026-12-22T17:05:35+00:00"                                # 12:05 ET


def st(name, ok, reason="", data=None):
    return {"name": name, "ok": ok, "reason": reason, "at": HEARD, "data": data or {},
            "cost_usd": 0.01, "latency_s": 1.0}


def nvda(**kw):
    """Today's real NVDA S&P downgrade, stopped at the stock (12:03 move, heard 12:05)."""
    base = {"id": "n1", "ticker": "NVDA", "day": DAY.isoformat(), "platform": "x",
            "author": "deitaone", "headline": "VERBATIM POST TEXT", "url": "https://x.com/d/1",
            "published_at": "2026-12-22T17:05:31+00:00", "heard_at": HEARD,
            "outcome": "unconfirmed", "direction": "down",
            "steps": [st("filter", True, "fresh: 0.2 min old", {"age_min": 0.2}),
                      st("judge", True, "down, sentiment -0.60, materiality 0.60"),
                      st("verdict", True, "down, sentiment -0.60, materiality 0.60"),
                      st("stock", False, "move +0.31% not ≥ 0.4% down (window 300 s)",
                         {"move_pct": 0.31, "surge_x": 1.4, "confirm_s": 300.0}),
                      st("options", None, "not read yet (stock not confirmed)"),
                      st("decision", False, "not confirmed: stock did not confirm",
                         {"tier": None})],
            "verdict": {"gist": "S&P cuts Nvidia's credit rating to AA-", "direction": "down",
                        "materiality": 0.6, "sentiment": -0.6, "relevant": True,
                        "is_new": True, "model": "secret-model"},
            "grading": {"lead_s": 3.8, "first_move_at": "2026-12-22T17:03:00+00:00",
                        "px0": 134.0, "px": {"1": 134.2, "5": 134.4, "10": 134.5}}}
    base.update(kw)
    return base


def states(path):
    return [n["state"] for n in path]


def fire(**kw):
    r = nvda(id="f1", outcome="would_trade", platform="benzinga", author=None,
             steps=[st("filter", True, "fresh", {"age_min": 0.5}), st("judge", True),
                    st("verdict", True),
                    st("stock", True, "volume 3.1×, move -0.62%",
                       {"move_pct": -0.62, "surge_x": 3.1}),
                    st("options", True, "puts mid +30.0%",
                       {"side": "puts", "mid_change_pct": 30.0}),
                    st("decision", True, "would trade (strong): long put",
                       {"tier": "strong", "confirm_s": 45.0}),
                    st("paper", True, "paper trade booked for 3 users @ $1.10",
                       {"booked": 3, "entry": 1.1, "trades": ["t1"],
                        "contract": {"strike": 134, "side": "put",
                                     "expiration": "2026-12-24"}})])
    r.update(kw)
    return r


# ------------------------------------------------------------------- path --

def test_nvda_stopped_at_stock_in_our_words():
    path = pp.build_path(nvda(), "NVDA")
    assert [n["key"] for n in path] == list(pp.NODES)
    assert states(path) == ["passed"] * 4 + ["stopped", "not_reached", "not_reached"]
    vals = {n["key"]: n["value"] for n in path}
    assert vals["heard"] == "4 s" and vals["fresh"] == "0.2 min" and vals["relevant"] == "new"
    assert vals["material"] == "0.6 · down" and vals["stock"] == "+0.31%"
    assert vals["options"] == "" and vals["trade"] == ""
    s = pp.summary(path, nvda())
    assert s["tone"] == "stopped" and s["at"] == "Stock"
    assert s["text"] == ("The move came at 12:03 PM, before the news reached us at 12:05 PM. "
                         "The price rose 0.31% instead of falling, so no trade.")
    assert pp.outcome_word(nvda()) == "Not confirmed"


def test_confirmed_strong_with_paper_trade():
    r = fire()
    paper = public_api.public_paper(r)
    path = pp.build_path(r, "NVDA", paper)
    assert states(path) == ["passed"] * 7
    vals = {n["key"]: n["value"] for n in path}
    assert vals["options"] == "puts +30%" and vals["trade"] == "134P Dec 24"
    s = pp.summary(path, r)
    assert s == {"tone": "confirmed", "at": None,
                 "text": "Confirmed in 45 s — stock and options agree. "
                         "Paper trade booked: 134P Dec 24 at $1.10."}
    assert pp.outcome_word(r, paper) == "Traded"
    assert "user" not in str(path) + str(s)


def test_listen_only_and_same_move():
    r = fire(steps=fire()["steps"][:-1])                         # no paper step
    path = pp.build_path(r, "NVDA")
    assert path[-1]["value"] == "listen only" and path[-1]["state"] == "passed"
    assert pp.outcome_word(r) == "Confirmed"
    same = fire(outcome="repeat", steps=fire()["steps"][:5] + [
        st("decision", True, "same move", {"tier": "strong", "same_move_of": "f0"})])
    p2 = pp.build_path(same, "NVDA")
    assert p2[-1]["state"] == "neutral" and p2[-1]["value"] == "same move"
    assert pp.summary(p2, same)["tone"] == "neutral"


def test_pending_shows_checking_then_not_reached():
    r = nvda(outcome="pending", steps=nvda()["steps"][:3])
    path = pp.build_path(r, "NVDA")
    assert states(path) == ["passed"] * 4 + ["checking", "not_reached", "not_reached"]
    assert pp.summary(path, r) == {"tone": "checking", "at": "Stock", "text": "Being checked now."}
    assert pp.outcome_word(r) == "Checking"


def test_judge_fails_map_to_relevant_or_material():
    off = nvda(outcome="weak", steps=[st("filter", True, data={"age_min": 1}),
                                      st("judge", False, "not relevant; no clear direction")])
    p = pp.build_path(off, "NVDA")
    assert states(p)[:3] == ["passed", "passed", "stopped"] and p[2]["value"] == "off-topic"
    assert p[2]["why"] == "Not about NVDA." and set(states(p)[3:]) == {"not_reached"}
    weak = nvda(outcome="weak", steps=[st("filter", True), st("judge", True),
                                       st("verdict", False, "materiality 0.30 < 0.6")],
                verdict={"gist": "g", "direction": "up", "materiality": 0.3})
    p = pp.build_path(weak, "NVDA")
    assert states(p)[:4] == ["passed", "passed", "passed", "stopped"]
    assert p[3]["value"] == "0.3 · up" and "not big enough" in p[3]["why"]
    assert pp.summary(p, weak)["at"] == "Material"
    assert "0.6" not in p[3]["why"]                         # thresholds never shown


def test_filter_stale_and_repeat():
    stale = nvda(outcome="dropped", verdict=None,
                 steps=[st("filter", False, "stale: 42 min old > 15", {"age_min": 42.4})])
    p = pp.build_path(stale, "NVDA")
    assert states(p)[:2] == ["passed", "stopped"] and p[1]["value"] == "42 min"
    assert pp.outcome_word(stale) == "Stale"
    rep = nvda(id="r2", outcome="repeat", verdict=None,
               steps=[st("filter", False, "repeat of S&P cuts …",
                         {"age_min": 1, "repeat_of": "n1"})])
    p = pp.build_path(rep, "NVDA", gist_of={"n1": "S&P cuts Nvidia's credit rating"})
    assert states(p)[:3] == ["passed", "passed", "stopped"] and p[2]["value"] == "repeat"
    assert "S&P cuts Nvidia's credit rating" in p[2]["why"]


def test_options_contradict_stops_at_options():
    r = nvda(steps=nvda()["steps"][:3] + [
        st("stock", True, "volume 3×", {"move_pct": -0.6, "surge_x": 3.0}),
        st("options", False, "options contradict: calls mid +40%",
           {"contradict": {"side": "calls", "mid_change_pct": 40.0}}),
        st("decision", False, "not confirmed: options contradict the stock move")])
    p = pp.build_path(r, "NVDA")
    assert states(p) == ["passed"] * 5 + ["stopped", "not_reached"]
    assert p[5]["value"] == "calls +40%" and "other way" in p[5]["why"]


def test_options_neutral_then_too_small():
    r = nvda(steps=nvda()["steps"][:3] + [
        st("stock", True, "volume 2.1×", {"move_pct": -0.45, "surge_x": 2.1}),
        st("options", None, "neutral: puts mid +3%"),
        st("decision", False, "not confirmed: stock confirm too small without options backing")])
    p = pp.build_path(r, "NVDA")
    assert states(p) == ["passed"] * 5 + ["neutral", "stopped"]
    assert p[5]["value"] == "quiet" and p[6]["value"] == "too small"
    closed = nvda(steps=nvda()["steps"][:3] + [
        st("stock", True, "", {"move_pct": -0.9}),
        st("options", None, "options market closed — options open 09:33 ET"),
        st("decision", False, "not confirmed: stock confirm too small without options backing")])
    assert pp.build_path(closed, "NVDA")[5]["value"] == "closed"


def test_closeout_cut_by_close_stops_where_it_was():
    r = nvda(steps=nvda()["steps"][:3] + [
        st("decision", False, "session ended — cut off by the close",
           {"tier": None, "session_ended": True, "cut_by_close": True})])
    p = pp.build_path(r, "NVDA")
    assert states(p) == ["passed"] * 4 + ["stopped", "not_reached", "not_reached"]
    assert p[4]["value"] == "closed" and "too close to the close" in p[4]["why"]
    assert pp.outcome_word(r) == "Cut off by close"


def test_errors_and_reasons_never_leak():
    r = nvda(outcome="error", steps=[st("filter", True), st("judge", True),
                                     st("verdict", False, "TimeoutError: gateway secret-host")])
    p = pp.build_path(r, "NVDA")
    assert p[3]["state"] == "stopped" and p[3]["value"] == "error"
    text = str(p) + str(pp.summary(p, r))
    for leak in ("TimeoutError", "secret-host", "window 300", "sentiment -0.60"):
        assert leak not in text
    text = str(pp.build_path(nvda(), "NVDA"))
    assert "window" not in text and "≥" not in text


def test_market_item_heard_live_and_own_words():
    tape = {"id": "t1", "ticker": "NVDA", "day": DAY.isoformat(), "platform": "tape",
            "headline": "NVDA -0.8% on 3.1× volume", "heard_at": "2026-12-22T17:06:00+00:00",
            "published_at": "2026-12-22T17:06:00+00:00", "outcome": "repeat", "verdict": None,
            "steps": [st("filter", False, "move already explained by today's story: x",
                         {"age_min": 0.0})]}
    p = pp.build_path(tape, "NVDA")
    assert p[0]["value"] == "live" and states(p)[:3] == ["passed", "passed", "stopped"]
    assert "already explained" in p[2]["why"]
    assert public_api.own_gist(tape) == "Volume spike -0.8% on 3.1× volume"
    nowhy = dict(tape, outcome="dropped", steps=[st("filter", True),
                                                 st("verdict", False, "no reason found")])
    p = pp.build_path(nowhy, "NVDA")
    assert p[2]["state"] == "stopped" and p[2]["value"] == "no reason"


# ------------------------------------------------------------------ chart --

def bars_around(heard: datetime, closes):
    """1-min bars starting 10 min before ``heard``'s minute."""
    t0 = heard.replace(second=0) - timedelta(minutes=10)
    return [Bar(ts=t0 + timedelta(minutes=i), open=c, high=c, low=c, close=c, volume=1000)
            for i, c in enumerate(closes)]


def test_chart_from_cached_bars():
    heard = datetime.fromisoformat(HEARD)
    closes = [134.0] * 8 + [133.0, 133.2, 133.4, 133.5, 133.6] + [133.8] * 20
    c = pp.build_chart(nvda(), bars_around(heard, closes), NOW)
    assert c["source"] == "bars" and c["t0"] == HEARD
    # the reference is the last close finished before heard (12:04 bar → 133.4)
    zero = [pt for pt in c["points"] if abs(pt[1]) < 1e-9]
    assert zero and all(-10 <= pt[0] <= 20 for pt in c["points"])
    assert c["move_min"] == round(-155 / 60, 2) and c["confirm_min"] is None
    assert c["points"] == sorted(c["points"])
    f = fire(heard_at=HEARD)
    assert pp.build_chart(f, bars_around(heard, closes), NOW)["confirm_min"] == 0.75


def test_chart_stops_at_now_and_falls_back_to_follow_ups():
    heard = datetime.fromisoformat(HEARD)
    early = heard + timedelta(seconds=30)
    c = pp.build_chart(nvda(), bars_around(heard, [134.0] * 30), early)
    assert max(p[0] for p in c["points"]) <= 0.5
    c = pp.build_chart(nvda(), None, NOW)                       # restart: no cached bars
    assert c["source"] == "follow_ups"
    assert c["points"][0] == [0.0, 0.0] and [p[0] for p in c["points"]] == [0, 1, 5, 10]
    assert pp.build_chart(nvda(grading={}), None, NOW) is None
    assert pp.build_chart(nvda(heard_at=None), None, NOW) is None


# ---------------------------------------------------------------- payload --

def test_payload_latest_earlier_and_pills():
    x_noise = nvda(id="x9", outcome="dropped", verdict=None, heard_at="2026-12-22T17:01:00+00:00",
                   headline="lol VERBATIM", steps=[st("filter", False, "too short (3 chars)")])
    tape = {"id": "t1", "ticker": "NVDA", "day": DAY.isoformat(), "platform": "tape",
            "headline": "NVDA -0.8% on 3.1× volume", "heard_at": "2026-12-22T17:06:00+00:00",
            "outcome": "repeat", "verdict": None,
            "steps": [st("filter", False, "move already explained", {"age_min": 0})]}
    rows = [nvda(), fire(heard_at="2026-12-22T15:00:00+00:00"), tape, x_noise]
    b = public_api.build_payload("NVDA", DAY, "listening", None, rows, None, now=NOW,
                                 sources=["Benzinga", "X 2"])
    assert b["latest"]["gist"] == "S&P cuts Nvidia's credit rating to AA-"
    assert b["latest"]["summary"]["at"] == "Stock" and b["latest"]["chart"]["source"] == "follow_ups"
    words = [(e["gist"], e["outcome_word"]) for e in b["earlier"]]
    # a volume spike with nothing more to say is counted in one line, not listed
    assert words == [("S&P cuts Nvidia's credit rating to AA-", "Traded")]
    assert b["volume_spikes"] == {"before_open": 0, "since_open": 1}
    assert b["pills"] == {"sources": ["Benzinga", "X 2"], "heard_n": 4, "material_n": 2,
                          "paper_booked_n": 1}
    text = str(b)
    for leak in ("VERBATIM", "secret-model", "headline", "steps", "users", "window 300"):
        assert leak not in text


class Tape:
    def __init__(self, bars):
        self._b = bars
        self.reads = 0

    def bars(self, t):
        self.reads += 1
        return self._b if t == "NVDA" else []


class Svc:
    def __init__(self, tape):
        self.settings = SimpleNamespace(enabled=True, min_materiality=0.6,
                                        listeners={"benzinga": True, "x": True, "edgar": True,
                                                   "tape": True, "wires": False})
        self.window_open = True
        self.tickers = {"NVDA": "NVIDIA"}
        self.on_demand = {}
        self.excluded = frozenset()
        self.analysts = {"NVDA": SimpleNamespace(d=SimpleNamespace(tape=tape))}
        self.parts = SimpleNamespace(listeners={})
        self.sources = [SourceRow("NVDA", "x", "nvidia"), SourceRow("NVDA", "x", "nvidianews"),
                        SourceRow("NVDA", "x", "off", enabled=False),
                        SourceRow("NVDA", "edgar", "1045810"), SourceRow("NVDA", "wire", "gnw"),
                        SourceRow("*", "x", "deitaone"), SourceRow("AMD", "x", "amd")]

        class Store:
            async def items(self, **kw):
                return [nvda()]
        self.store = Store()

    def listener_enabled(self, key):
        return bool(self.settings.enabled and self.settings.listeners.get(key, False))

    def _analyst_snapshot(self, t):
        return None


def test_route_uses_cached_bars_and_plain_source_labels():
    heard = datetime.fromisoformat(HEARD)
    tape = Tape(bars_around(heard, [134.0] * 8 + [133.0] * 25))
    svc = Svc(tape)
    app = FastAPI()
    app.include_router(public_api.build_router(get_service=lambda r: svc,
                                               get_store=lambda r: svc.store,
                                               clock=lambda: NOW))
    app.dependency_overrides[get_current_user] = lambda: {"auth": "admin"}
    body = TestClient(app).get("/simmer/news/NVDA/today").json()
    assert body["latest"]["chart"]["source"] == "bars" and tape.reads >= 1
    assert body["pills"]["sources"] == ["Benzinga", "X 2", "Market desk", "SEC", "Volume"]
    assert "nvidianews" not in str(body) and "deitaone" not in str(body["pills"])
    # the tape listener is the fallback when the analyst has no tape
    svc.analysts = {}
    svc.parts = SimpleNamespace(listeners={"tape": tape})
    assert public_api.tape_bars(svc, "NVDA")
    assert public_api.tape_bars(None, "NVDA") is None


# ---- review batch 11 LOWs -------------------------------------------------
def _row(**kw):
    base = {"id": "r1", "platform": "x", "outcome": "unconfirmed", "direction": "down",
            "heard_at": "2026-12-22T17:05:35+00:00", "steps": [],
            "verdict": {"materiality": 0.6, "direction": "down"}}
    base.update(kw)
    return base


def test_low1_crash_in_stock_or_options_is_not_a_market_verdict():
    from app.path_a.listen import public_path as pp
    st = [{"name": "filter", "ok": True}, {"name": "judge", "ok": True},
          {"name": "verdict", "ok": True},
          {"name": "stock", "ok": False, "reason": "KeyError: 'close'", "data": {}}]
    p = {n["key"]: n for n in pp.build_path(_row(outcome="error", steps=st), "NVDA")}
    assert p["stock"]["why"] == "The check failed — no call."
    st = st[:3] + [{"name": "stock", "ok": True, "data": {"move_pct": -0.9}},
                   {"name": "options", "ok": False, "reason": "TimeoutError", "data": {}}]
    p = {n["key"]: n for n in pp.build_path(_row(outcome="error", steps=st), "NVDA")}
    assert p["options"]["why"] == "The check failed — no call."
    assert "other way" not in p["options"]["why"]


def test_low2_would_trade_without_paper_step_says_booking_when_paper_is_on():
    from app.path_a.listen import public_path as pp
    st = [{"name": "filter", "ok": True}, {"name": "judge", "ok": True},
          {"name": "verdict", "ok": True}, {"name": "stock", "ok": True, "data": {}},
          {"name": "options", "ok": True, "data": {}},
          {"name": "decision", "ok": True, "data": {"tier": "strong"}}]
    row = _row(outcome="would_trade", steps=st)
    on = pp.build_path(row, "NVDA", None, paper_on=True)[-1]
    assert on["state"] == "checking" and "Booking" in on["why"]
    off = pp.build_path(row, "NVDA", None, paper_on=False)[-1]
    assert off["value"] == "listen only"


def test_low3_no_thresholds_reach_the_user():
    from app.path_a.listen import public_path as pp
    from app.path_a.listen.public_api import paper_reason_words
    st = [{"name": "filter", "ok": True}, {"name": "judge", "ok": True},
          {"name": "verdict", "ok": True},
          {"name": "stock", "ok": False, "reason": "move -0.10% not ≥ 0.4%; volume 1.2× < 2.5×",
           "data": {"move_pct": -0.10, "surge_x": 1.2}}]
    why = {n["key"]: n for n in pp.build_path(_row(steps=st), "NVDA")}["stock"]["why"]
    assert "needs" not in why and "0.4" not in why and "2.5" not in why
    w = paper_reason_words("spread 22.0% > 15%")
    assert w == "the option spread was too wide" and "15" not in w
    assert paper_reason_words("no new paper trades after 15:40 ET") == "outside paper-trading hours"
    assert paper_reason_words("weird internal thing") == "not booked"


def test_low4_why_search_not_run_says_not_looked_up():
    from app.path_a.listen import public_path as pp
    st = [{"name": "filter", "ok": True},
          {"name": "verdict", "ok": False, "reason": "cost cap", "data": {"searched": False}}]
    p = {n["key"]: n for n in pp.build_path(_row(platform="tape", outcome="weak", steps=st), "NVDA")}
    assert p["relevant"]["value"] == "not looked up"
    assert "No public reason found" not in p["relevant"]["why"]


def test_booking_goes_to_not_booked_after_a_few_minutes():
    from datetime import datetime, timedelta, timezone
    from app.path_a.listen import public_path as pp
    at = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
    st = [{"name": "filter", "ok": True}, {"name": "judge", "ok": True},
          {"name": "verdict", "ok": True}, {"name": "stock", "ok": True, "data": {}},
          {"name": "options", "ok": True, "data": {}},
          {"name": "decision", "ok": True, "at": at.isoformat(), "data": {"tier": "strong"}}]
    row = _row(outcome="would_trade", steps=st)
    fresh = pp.build_path(row, "NVDA", None, paper_on=True, now=at + timedelta(seconds=20))[-1]
    assert fresh["state"] == "checking"
    old = pp.build_path(row, "NVDA", None, paper_on=True, now=at + timedelta(hours=3))[-1]
    assert old["state"] == "passed" and old["why"] == "No paper trade: not booked."
    assert pp.summary(pp.build_path(row, "NVDA", None, paper_on=True,
                                    now=at + timedelta(hours=3)), row)["tone"] == "confirmed"


# ------------------------- the volume watch: move first, reason second --

def _vol(outcome, verdict_step, *more, **kw):
    return {"id": "t9", "ticker": "NVDA", "day": DAY.isoformat(), "platform": "tape",
            "headline": "NVDA +1.0% on 4.0× volume", "heard_at": HEARD, "published_at": HEARD,
            "outcome": outcome, "direction": "up",
            "steps": [st("filter", True, "fresh", {"age_min": 0.1}), verdict_step, *more], **kw}


STOCK_OK = st("stock", True, "volume 4.0×, move +1.00%", {"move_pct": 1.0, "surge_x": 4.0})
OPT_OK = st("options", True, "calls +30%", {"side": "calls", "mid_change_pct": 30.0})


def test_volume_item_path_move_first():
    wait = st("verdict", None, "the move is checked first", {"move_first": True, "searched": False})
    # still being checked: the reason waits, the stock is the live step
    p = {n["key"]: n for n in pp.build_path(_vol("pending", wait), "NVDA")}
    assert p["relevant"]["state"] == "neutral" and p["relevant"]["value"] == "move first"
    assert p["stock"]["state"] == "checking"
    # the move did not qualify: stops at the stock, nothing was looked up
    flat = st("stock", False, "move +0.10% not ≥ 0.4% up (window 300 s)", {"move_pct": 0.1})
    row = _vol("unconfirmed", st("verdict", None, "not searched: the move did not qualify",
                                 {"move_first": True, "searched": False}),
               flat, st("options", None, "not read yet (stock not confirmed)"),
               st("decision", False, "not confirmed: stock did not confirm", {"tier": None}))
    path = pp.build_path(row, "NVDA")
    p = {n["key"]: n for n in path}
    assert p["relevant"]["state"] == "neutral" and p["stock"]["state"] == "stopped"
    assert pp.summary(path, row)["at"] == "Stock"


def test_volume_item_stopped_at_the_reason_keeps_the_checks_it_passed():
    for fail, value in (("none", "no reason"), ("direction", "other way")):
        row = _vol("unconfirmed",
                   st("verdict", False, "internal words 0.6", {"move_first": True,
                                                                "searched": True, "fail": fail}),
                   STOCK_OK, OPT_OK,
                   st("decision", False, "not confirmed: no public reason found for the move",
                      {"tier": None, "unexplained": True}))
        path = pp.build_path(row, "NVDA")
        p = {n["key"]: n for n in path}
        assert p["relevant"]["state"] == "stopped" and p["relevant"]["value"] == value
        assert p["stock"]["state"] == "passed" and p["options"]["state"] == "passed"
        assert p["trade"]["state"] == "not_reached"
        assert "0.6" not in str(path) and "internal" not in str(path)
    weak = _vol("unconfirmed",
                st("verdict", False, "too weak (sentiment +0.30 weaker than ±0.6)",
                   {"move_first": True, "searched": True, "fail": "weak"}),
                STOCK_OK, OPT_OK, st("decision", False, "not confirmed: the reason found is too weak"))
    p = {n["key"]: n for n in pp.build_path(weak, "NVDA")}
    assert p["relevant"]["state"] == "passed" and p["material"]["state"] == "stopped"
    assert p["stock"]["state"] == "passed" and "0.6" not in str(p)


def test_volume_item_after_the_cutoff_reads_too_late():
    row = _vol("dropped", st("verdict", False, "not searched: after the last time a trade "
                             "can open today", {"searched": False, "cutoff": True}))
    p = {n["key"]: n for n in pp.build_path(row, "NVDA")}
    assert p["relevant"]["state"] == "stopped" and p["relevant"]["value"] == "too late"
    assert p["stock"]["state"] == "not_reached"


def test_volume_item_that_crashed_is_not_called_no_reason():
    row = _vol("error", st("verdict", None, "the move is checked first", {"move_first": True}),
               STOCK_OK, OPT_OK, st("verdict", False, "RuntimeError: boom"))
    p = {n["key"]: n for n in pp.build_path(row, "NVDA")}
    assert p["relevant"]["state"] == "stopped" and p["relevant"]["value"] == "error"
    assert "failed" in p["relevant"]["why"] and "No public reason" not in str(p)
