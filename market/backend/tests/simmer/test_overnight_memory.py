"""Path B's running decision (docs/simmer_path_b_spec.md §C10 "One owner, one memory").

An RQ ticker is owned by the overnight loop alone for the day. Every check is judged
against the LAST confirmed call, can end in wait or the other side, and every confirmed
change reaches the user — acknowledged or not."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app import simmer_config, supabase_admin
from app import simmer_overnight as ov
from app import simmer_overnight_combiner as cb
from app import simmer_premium_tracker as pt
from app import simmer_watcher as sw

ET = ZoneInfo("America/New_York")
T0 = datetime(2026, 12, 16, 9, 33, tzinfo=ET)
PUTS, CALLS = {"97": 3.0, "95": 2.0}, {"103": 2.0, "105": 1.0}


class Tape:
    """Drives the REAL tracker + `advance`, one 3-minute check at a time."""

    def __init__(self, *, gap: float, crowd="lone", scored=None):
        self.gap, self.crowd, self.scored = gap, crowd, scored
        self.dir = "down" if gap < 0 else "up"
        self.state, self.now, self.log = None, T0, []

    def tick(self, spot, put_x, call_x, n=1, step_min=3):
        for _ in range(n):
            puts = {k: v * put_x for k, v in PUTS.items()}
            calls = {k: v * call_x for k, v in CALLS.items()}
            toward, opp = ((PUTS, puts), (CALLS, calls)) if self.dir == "down" \
                else ((CALLS, calls), (PUTS, puts))
            v = pt.analyze(direction=self.dir, crowd=self.crowd, gap=self.gap,
                           baseline=toward[0], latest=toward[1], spot_baseline=100.0,
                           spot_now=spot, opp_baseline=opp[0], opp_latest=opp[1])
            self.state = cb.advance(self.state, {**v, "dir": self.dir, "gap": self.gap,
                                                 "spot_baseline": 100.0},
                                    self.scored, now=self.now)
            if not self.log or self.log[-1] != self.state["call"]:
                self.log.append(self.state["call"])
            self.now += timedelta(minutes=step_min)
        return self.state["call"]


# ── the reported case: gapped down, called bull put, keeps diving ───────────
@pytest.mark.parametrize("crowd", ["lone", "sector_wide"])
def test_gap_down_bull_put_that_keeps_diving_goes_wait_then_bear_call(crowd):
    t = Tape(gap=-0.05, crowd=crowd)
    assert t.tick(100.0, 0.85, 0.95, n=4) == "sell_bull_put"     # fear premium crushing, holding
    t.tick(97.5, 1.15, 0.8)                                     # starts diving
    assert t.state["call"] == "sell_bull_put"                    # one check is not a confirmation
    t.tick(96.5, 1.3, 0.7)
    assert t.state["call"] == "wait"                             # ~3 min → off the bull put
    t.tick(95.0, 1.5, 0.6, n=40)                                # two more hours down there
    assert t.state["call"] == "sell_bear_call"                   # held → the other side
    assert t.log == ["wait", "sell_bull_put", "wait", "sell_bear_call"]
    assert t.state["prev"]["call"] == "wait"


def test_gap_up_bull_put_that_gives_it_all_back_can_reach_bear_call():
    """The tracker alone can never say bear-call here (retracing → wait/skip only)."""
    t = Tape(gap=0.04)
    assert t.tick(100.5, 0.95, 1.1, n=4) == "sell_bull_put"
    t.tick(95.5, 1.6, 0.5, n=40)
    assert t.log == ["wait", "sell_bull_put", "wait", "sell_bear_call"]
    t.tick(99.5, 1.0, 1.0, n=3)                                 # bounces back → off again
    assert t.state["call"] != "sell_bear_call"


def test_slow_slide_without_option_confirmation_stands_down_but_does_not_flip():
    t = Tape(gap=-0.05)
    t.tick(100.0, 0.85, 0.95, n=4)
    t.tick(98.0, 0.9, 0.9, n=6)                                 # price against, options neutral
    assert t.log == ["wait", "sell_bull_put", "wait"]


def test_mirror_bear_call_squeezed_up_gets_off_and_can_turn():
    t = Tape(gap=-0.05, crowd="sector_wide")
    assert t.tick(99.5, 1.2, 0.9, n=4) == "sell_bear_call"
    t.tick(104.5, 0.5, 1.6, n=40)
    assert t.log == ["wait", "sell_bear_call", "wait", "sell_bull_put"]


def test_one_noisy_check_changes_nothing():
    t = Tape(gap=-0.05)
    t.tick(100.0, 0.85, 0.95, n=4)
    t.tick(97.0, 1.2, 0.8)
    t.tick(100.0, 0.85, 0.95)
    t.tick(97.0, 1.2, 0.8)
    t.tick(100.0, 0.85, 0.95)
    assert t.log == ["wait", "sell_bull_put"] and t.state["pending"] is None


def test_data_gap_is_not_confirmation():
    t = Tape(gap=-0.05)
    t.tick(100.0, 0.85, 0.95, n=4)
    t.tick(97.0, 1.2, 0.8)
    t.now += timedelta(minutes=40)                              # feed was out
    t.tick(97.0, 1.2, 0.8)
    assert t.state["call"] == "sell_bull_put"                    # clock restarted
    t.tick(97.0, 1.2, 0.8)
    assert t.state["call"] == "wait"


def test_the_first_sell_call_holds_for_the_entry_window_like_any_other():
    """No trade on one opening read: the day opens on wait and the 9-minute window applies."""
    t = Tape(gap=-0.05, scored={"call": "sell_bull_put", "confidence": 75})
    for minute in range(9):
        assert t.tick(100.0, 0.85, 0.95, step_min=1) == "wait", minute
        assert t.state["pending"]["call"] == "sell_bull_put"
    assert t.state["confirmed"] is False and not t.state.get("side")
    assert t.tick(100.0, 0.85, 0.95) == "sell_bull_put"
    assert t.state["confirmed"] is True and t.state["confidence"] == 75 and t.state["flips"] == 0


def test_an_opening_lean_that_does_not_hold_never_becomes_a_call():
    t = Tape(gap=-0.05)
    t.tick(100.0, 0.85, 0.95, n=3, step_min=2)
    t.tick(97.0, 1.2, 0.8, step_min=2)                           # turns before the window is up
    t.tick(100.0, 0.85, 0.95, n=4, step_min=2)
    assert t.log == ["wait"]                                     # the clock started over
    t.tick(100.0, 0.85, 0.95, step_min=2)
    t.tick(100.0, 0.85, 0.95)
    assert t.log == ["wait", "sell_bull_put"]


async def test_one_mixed_opening_read_does_not_cancel_an_older_trade(monkeypatch):
    """Held bull put, scored call agrees, the first read is mixed and the rest back it."""
    t = Tape(gap=-0.05, scored={"call": "sell_bull_put", "confidence": 75})
    db = FakeDB(None).install(monkeypatch)
    db.alerts = [_ready(exp="2027-01-15")]
    db.analyses = [{"symbol": "ARM", "combiner": {"final": {"call": "sell_bull_put"}}}]

    async def check(*tape):
        t.now = datetime.now(timezone.utc) if t.state is None else t.now
        t.tick(*tape)
        db.row["verdict"]["live"] = {**t.state, "read_at": datetime.now(timezone.utc).isoformat()}
        await sw.overnight_alert_fanout("2026-12-16")
    await check(97.0, 1.2, 0.8)
    assert t.state["call"] == "wait"                             # the opening read disagrees
    for _ in range(10):
        await check(100.0, 0.85, 0.95)
    assert t.state["call"] == "sell_bull_put"
    assert [a["id"] for a in db.alerts if a["state"] == "ready"] == ["r1"]
    assert not [a for a in db.rows if a["state"] == "exit"]


async def test_opening_call_that_holds_still_exits_the_older_trade(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.alerts = [_ready()]
    db.set_live("wait", 30, 0)
    db.row["verdict"]["live"]["confirmed"] = False
    assert await sw.overnight_alert_fanout("2026-12-16") == 0
    db.row["verdict"]["live"]["confirmed"] = True
    assert await sw.overnight_alert_fanout("2026-12-16") == 1


def test_memory_survives_a_json_round_trip():
    import json
    t = Tape(gap=-0.05)
    t.tick(100.0, 0.85, 0.95, n=4)
    t.tick(97.0, 1.2, 0.8)
    t.state = json.loads(json.dumps(t.state))                    # restart
    t.tick(97.0, 1.2, 0.8)
    assert t.state["call"] == "wait"


def test_graded_reactive_call_is_unchanged_without_direction():
    """The forward-test columns pass no `dir`, so their rule stays exactly the old one:
    a still-falling gap-down name does not flip a scored bull-put."""
    live = {"call": "sell_bear_call", "confidence": 80, "mean_ratio": 1.4,
            "underlying_trend": "extending"}
    scored = {"call": "sell_bull_put", "confidence": 80}
    assert cb.reactive_call(scored, live)["call"] == "wait"
    assert cb.reactive_call(scored, {**live, "dir": "down"})["call"] == "sell_bear_call"


def test_card_shows_the_running_decision():
    v = {"call": "sell_bull_put", "confidence": 80, "dir": "down", "gap": -0.05,
         "live": {"call": "wait", "confidence": 30, "source": "against_last_call",
                  "reasons": ["stock has moved 3.0% against the Sell bull-put"],
                  "at": "2026-12-16T10:12:00-05:00", "prev": {"call": "sell_bull_put"}}}
    r = cb.reconcile(v, None, {"final": {"call": "sell_bull_put", "confidence": 80}})
    assert r["call"] == "wait"
    assert "was Sell bull-put until 10:12 ET" in r["steps"][-1]["detail"]


# ── refresh_analysis persists the memory ────────────────────────────────────
async def test_refresh_advances_and_persists_the_decision(monkeypatch):
    row = {"symbol": "MU", "expiration": "2026-12-18", "session_date": "x", "dir": "down",
           "gap": -0.05, "crowd": "lone", "strikes": [97, 95], "side": "put",
           "baseline": PUTS, "spot_baseline": 100.0, "verdict": {}, "live_baseline_at": "2026-12-16T09:31:00-05:00",
           "opp": {"side": "call", "strikes": [103, 105], "baseline": CALLS}}
    feed = {"live": {"latest": {"97": 2.5, "95": 1.7}, "volume": {}, "spot_now": 100.0,
                     "opp_latest": {"103": 1.9, "105": 0.95}}}

    async def _rows(session): return [row]
    async def _an(session): return []
    async def _up(r): row.update(r); return True
    async def _live(*a, **k): return feed["live"]
    monkeypatch.setattr(supabase_admin, "list_simmer_overnight", _rows)
    monkeypatch.setattr(supabase_admin, "list_simmer_overnight_analysis", _an)
    monkeypatch.setattr(supabase_admin, "upsert_simmer_overnight", _up)
    monkeypatch.setattr(ov, "refresh_live", _live)
    logged = []

    async def _log(r): logged.append(("simmer_overnight_calls", r)); return True
    monkeypatch.setattr(ov, "log_call", _log)

    await ov.refresh_analysis(object())
    first = row["verdict"]["live"]
    assert first["call"] == "wait" and first["pending"]["call"] == "sell_bull_put"
    # the new call is written to the call log once (spec §9.1)
    assert [(t, r["symbol"], r["call"], r["prev_call"]) for t, r in logged] == \
        [("simmer_overnight_calls", "MU", "wait", None)]
    feed["live"] = {**feed["live"], "latest": {}, "spot_now": None}      # no usable quotes
    await ov.refresh_analysis(object())
    assert row["verdict"]["live"] == first                               # carried, not advanced
    assert len(logged) == 1                                              # no change, no row


# ── ownership: RQ rows never reach the regular sweep ────────────────────────
_OVL = {"overnight": {"gap": -0.05}}


def _serves(mp, *symbols):
    """The overnight engine can currently read exactly these names."""
    async def _check(rows):
        return lambda r: supabase_admin.has_rq_overlay(r) and r["symbol"] in symbols
    mp.setattr(ov, "owner_check", _check)


async def test_union_skips_rq_rows_per_user(monkeypatch):
    async def _sm(*a, **k):
        return [{"symbol": "ARM", "expiration": None, "overrides": _OVL},
                {"symbol": "MU", "expiration": None, "overrides": _OVL},      # RQ user
                {"symbol": "MU", "expiration": None, "overrides": {}},        # opted-out user
                {"symbol": "TSLA", "expiration": None, "overrides": None}]
    monkeypatch.setattr(supabase_admin, "select_many", _sm)
    _serves(monkeypatch, "ARM", "MU")
    assert await sw.watchlist_union() == [("MU", None), ("TSLA", None)]
    _serves(monkeypatch)                         # overnight can't read them → never ownerless
    assert await sw.watchlist_union() == [("ARM", None), ("MU", None), ("TSLA", None)]


def _roster_row(**over):
    read = datetime(2026, 12, 16, 11, 0, tzinfo=ET)
    return {"symbol": "ARM", "session_date": "2026-12-16", "baseline": PUTS,
            "verdict": {"live": {"call": "wait", "read_at": read.isoformat()}}, **over}


@pytest.mark.parametrize("row,hm,open_,owned", [
    (_roster_row(), (11, 5), True, True),
    (_roster_row(), (11, 30), True, False),                      # feed dead for 30 min
    (_roster_row(), (17, 0), False, True),                       # after the close: last call stands
    (_roster_row(baseline=None, verdict={}), (9, 40), True, True),    # about to be captured
    (_roster_row(baseline=None, verdict={}), (9, 45), True, False),   # still no quotes
    (_roster_row(baseline=None, verdict={}), (17, 0), False, False),
    (_roster_row(verdict={}), (11, 0), True, False)])
def test_rq_owns_a_name_only_while_it_can_read_it(row, hm, open_, owned):
    assert ov.can_serve(row, datetime(2026, 12, 16, *hm, tzinfo=ET), open_) is owned


async def test_owner_check_falls_back_to_the_tag_when_the_roster_is_unreadable(monkeypatch):
    async def _none(s): return None
    monkeypatch.setattr(supabase_admin, "list_simmer_overnight", _none)
    tagged = {"symbol": "ARM", "overrides": _OVL}
    owns = await ov.owner_check([tagged])
    assert owns({"symbol": "ARM", "overrides": _OVL}) and not owns({"symbol": "ARM", "overrides": {}})

    async def _empty(s): return []
    monkeypatch.setattr(supabase_admin, "list_simmer_overnight", _empty)
    assert not (await ov.owner_check([tagged]))({"symbol": "ARM", "overrides": _OVL})


@pytest.mark.parametrize("enabled,expected", [(True, {"TSLA"}), (False, set())])
async def test_sweep_never_evaluates_rq_names(monkeypatch, enabled, expected):
    seen, researched = set(), set()

    async def _sm(*a, **k):
        return [{"symbol": "ARM", "expiration": None, "overrides": _OVL},
                {"symbol": "TSLA", "expiration": None, "overrides": {}}]

    async def _analyze(provider, db, sym, exp, **k):
        seen.add(sym); raise RuntimeError("stop here")

    async def _research(db, sym, provider=None, force=False, market_data=True):
        researched.add(sym); return {"symbol": sym}

    async def _noop(*a, **k): return None
    monkeypatch.setattr(supabase_admin, "select_many", _sm)
    _serves(monkeypatch, "ARM")
    monkeypatch.setattr(simmer_config, "sweep_enabled", lambda: enabled)
    monkeypatch.setattr(sw, "analyze_symbol", _analyze)
    monkeypatch.setattr(sw, "load_research", _research)
    for name in ("roll_expired_watchlist", "compute_regime", "process_alerts",
                 "process_off_hours_catalyst_events", "record_iv_history"):
        monkeypatch.setattr(sw, name, _noop)
    monkeypatch.setattr(sw, "apply_dispersion", lambda *a: None)
    monkeypatch.setattr(sw, "as_provider", lambda p: p)
    monkeypatch.setattr(sw.state, "market_open", True)
    monkeypatch.setattr(sw.simmer_hours, "status", lambda now=None: (True, "open"))
    await sw.sweep(object(), None)
    assert seen == expected
    assert "ARM" in researched                     # its news page stays fresh


# ── alerts ──────────────────────────────────────────────────────────────────
CFG = {"min_conf": 70, "rise": 5}


def _act(call, conf, shown=None):
    return sw._overnight_alert_action(call, conf, shown, CFG)


def _shown(call="sell_bull_put", state="overnight", ack=False, score=80):
    return {"call": call, "state": state, "acknowledged": ack, "score": score}


@pytest.mark.parametrize("ack", [False, True])
def test_every_change_of_call_gets_through_acknowledged_or_not(ack):
    s = _shown(ack=ack)
    assert _act("wait", 30, s) == "exit"
    assert _act("skip", 30, s) == "exit"
    assert _act("sell_bear_call", 85, s) == "enter"         # the other side
    assert _act("sell_bear_call", 60, s) == "exit"          # other side, weak → still warned


def test_unchanged_call_never_repops():
    assert _act("sell_bull_put", 95, _shown(ack=True)) is None
    assert _act("sell_bull_put", 82, _shown()) is None
    assert _act("sell_bull_put", 90, _shown()) == "update"
    assert _act("sell_bull_put", 55, _shown()) == "update"  # weaker: number follows, no sound
    assert _act("wait", 30, _shown("wait", "exit")) is None  # exit said once


def test_first_alert_needs_conviction():
    assert _act("sell_bear_call", 60) is None
    assert _act("sell_bear_call", 80) == "enter"
    assert _act("wait", 90) is None


def test_coming_back_from_wait_to_either_side_always_alerts():
    """Even below min_conf: after "it's off", the card must not change sides silently."""
    for call in ("sell_bear_call", "sell_bull_put"):
        assert _act(call, 55, _shown("wait", "exit")) == "enter"
    told = _shown("sell_bear_call", "exit")                 # the exit already said it
    assert _act("sell_bear_call", 69, told) is None
    assert _act("sell_bear_call", 80, told) == "enter"



class FakeDB:
    """simmer_* tables, just enough PostgREST to run the real fan-out."""

    def __init__(self, live, *, overlay=True):
        self.rows, self.settings, self.fail = [], [], set()
        self.watch = [{"user_id": "u1", "symbol": "ARM", "overrides": _OVL if overlay else {}}]
        self.row = {"symbol": "ARM", "expiration": "2026-12-18", "dir": "down", "gap": -0.05,
                    "verdict": {"live": live}}

    def install(self, mp):
        for n in ("select_many", "insert_unique", "update_rows"):
            mp.setattr(supabase_admin, n, getattr(self, n))

        async def _rows(s): return [self.row]
        async def _an(s): return self.analyses
        self.analyses = []
        mp.setattr(supabase_admin, "list_simmer_overnight", _rows)
        mp.setattr(supabase_admin, "list_simmer_overnight_analysis", _an)
        return self

    def set_live(self, call, conf, held_sec, read_ago=0, side="sell_bull_put"):
        now = datetime.now(timezone.utc)
        self.row["verdict"]["live"] = {
            "call": call, "confidence": conf, "reasons": ["stock has moved 3.0% against it"],
            "side": {"call": side} if side else {},
            "since": (now - timedelta(seconds=held_sec)).isoformat(),
            "read_at": (now - timedelta(seconds=read_ago)).isoformat()}

    async def select_many(self, table, select="*", filters=None, **kw):
        if table in self.fail:
            return None
        if table == "simmer_watchlist":
            return self.watch
        if table == "simmer_settings":
            return self.settings
        if table == "simmer_market_bias":
            return getattr(self, "biases", [])
        want = filters["state"].replace("in.(", "").replace("eq.", "").rstrip(")").split(",")
        return [{**a, "path": (a.get("payload") or {}).get("path")}
                for a in reversed(self.alerts) if a["state"] in want]

    async def insert_unique(self, table, row):
        if "insert" in self.fail:
            return None
        if row.get("replaces") and row["replaces"] in {r.get("replaces") for r in self.rows}:
            return False                                          # the unique index
        assert row["id"]                                          # an id of its own, made here
        self.rows.append({"acknowledged": False, **row, "id": f"a{len(self.rows)}"})
        return True

    async def update_rows(self, table, filters, values):
        if "update" in self.fail:
            return False
        ids = filters["id"].replace("in.(", "").replace("eq.", "").rstrip(")").split(",")
        for r in self.rows:
            if r["id"] in ids and not (filters.get("replaced_at") and r.get("replaced_at")):
                r.update(values)
        return True

    @property
    def alerts(self):
        """What the feed shows; `rows` is the whole table."""
        return [r for r in self.rows if not r.get("replaced_at")]

    @alerts.setter
    def alerts(self, rows):
        self.rows = rows


async def test_full_alert_story_bull_put_to_wait_to_bear_call(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.set_live("sell_bull_put", 80, 600)
    assert await sw.overnight_alert_fanout("2026-12-16") == 1
    assert await sw.overnight_alert_fanout("2026-12-16") == 0             # no repeat
    db.alerts[0]["acknowledged"] = True                                  # user dismissed it

    db.set_live("wait", 30, 200)
    assert await sw.overnight_alert_fanout("2026-12-16") == 1
    assert [(a["state"], a["structure"], a["acknowledged"]) for a in db.alerts] \
        == [("exit", "wait", False)]                                     # replaced, not appended
    assert db.alerts[0]["payload"]["exit"]["reason"].startswith("Was bull put, now wait: stock has moved")
    assert await sw.overnight_alert_fanout("2026-12-16") == 0

    db.set_live("sell_bear_call", 82, 600)
    assert await sw.overnight_alert_fanout("2026-12-16") == 1
    assert [(a["state"], a["structure"]) for a in db.alerts] == [("overnight", "sell_bear_call")]
    assert db.alerts[0]["payload"]["changed"]["reason"].startswith("Was wait, now bear call")


def _ready(id="r1", structure="bull_put", exp="2026-12-18"):
    return {"id": id, "user_id": "u1", "symbol": "ARM", "state": "ready", "structure": structure,
            "score": 78, "acknowledged": True, "expiration": exp,
            "payload": {"credit_mid": 1.1, "strikes": {"short": 95, "long": 90}}}


async def test_leftover_regular_ready_alert_is_corrected(monkeypatch):
    """The ARM/AMD/KLAC/SNDK case: a regular bull-put alert on a name RQ took over."""
    db = FakeDB(None).install(monkeypatch)
    db.alerts = [_ready()]
    db.set_live("sell_bull_put", 60, 900)
    assert await sw.overnight_alert_fanout("2026-12-16") == 0             # RQ agrees → leave it
    db.set_live("wait", 30, 600)
    assert await sw.overnight_alert_fanout("2026-12-16") == 1
    (x,) = db.alerts
    assert x["state"] == "exit" and x["payload"]["exit"]["from_structure"] == "bull_put"
    assert x["payload"]["strikes"] == {"short": 95, "long": 90}           # the legs you hold
    assert await sw.overnight_alert_fanout("2026-12-16") == 0


async def test_undecided_open_does_not_exit_regular_alerts(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.alerts = [_ready()]
    db.set_live("wait", 30, 900, side=None)                               # never had an opinion
    assert await sw.overnight_alert_fanout("2026-12-16") == 0
    db.analyses = [{"symbol": "ARM", "combiner": {"final": {"call": "sell_bear_call"}}}]
    assert await sw.overnight_alert_fanout("2026-12-16") == 1             # a scored read exists


async def test_each_expiry_gets_its_own_exit_and_survives_the_next_call(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.alerts = [_ready("r1", exp="2026-12-18"), _ready("r2", exp="2027-01-15")]
    db.set_live("sell_bear_call", 82, 600)
    assert await sw.overnight_alert_fanout("2026-12-16") == 3             # 2 exits + the new call
    exits = [a for a in db.alerts if a["state"] == "exit"]
    assert sorted(a["expiration"] for a in exits) == ["2026-12-18", "2027-01-15"]
    db.set_live("wait", 30, 200)
    assert await sw.overnight_alert_fanout("2026-12-16") == 1
    assert len([a for a in db.alerts if a["state"] == "exit"]) == 3       # none swallowed


async def test_iron_condor_is_not_reversed_by_a_sell_call(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.alerts = [_ready(structure="iron_condor")]
    db.set_live("sell_bull_put", 60, 900)
    assert await sw.overnight_alert_fanout("2026-12-16") == 0
    db.set_live("wait", 30, 900)
    assert await sw.overnight_alert_fanout("2026-12-16") == 1


async def test_overnight_opt_out_still_gets_the_exit_of_a_regular_pick(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.settings = [{"user_id": "u1", "notify_overnight": False}]
    db.alerts = [_ready()]
    db.set_live("sell_bear_call", 85, 900)
    assert await sw.overnight_alert_fanout("2026-12-16") == 1
    assert [a["state"] for a in db.alerts] == ["exit"]                    # exit yes, new pick no


async def test_alerts_run_with_the_llm_analyzer_off(monkeypatch):
    """The overnight engine owns these names either way."""
    import asyncio
    ran = []

    async def _fan(session): ran.append(session)
    async def _one(*a, **k): return 1
    async def _rows(*a): return [{"symbol": "ARM"}]
    async def _stop(*a): raise asyncio.CancelledError
    monkeypatch.setattr(sw, "overnight_alert_fanout", _fan)
    monkeypatch.setattr(sw.simmer_hours, "status", lambda *a: (True, "open"))
    monkeypatch.setattr(sw, "_should_import", lambda *a: False)
    monkeypatch.setattr(sw, "_should_catalyst", lambda *a: False)
    monkeypatch.setattr(simmer_config, "setup_loaded", lambda: True)
    monkeypatch.setattr(simmer_config, "overnight_llm", lambda: {"enabled": False})
    monkeypatch.setattr(supabase_admin, "list_simmer_overnight", _rows)
    monkeypatch.setattr(ov, "refresh_analysis", _one)
    monkeypatch.setattr(ov, "run_import", _one)
    monkeypatch.setattr(sw.asyncio, "sleep", _stop)
    with pytest.raises(asyncio.CancelledError):
        await sw.overnight_loop(object(), "America/New_York")
    assert len(ran) == 1


def test_llm_recall_is_reachable_after_a_confirmed_flip():
    from app.simmer_overnight_catalyst import _recall_target
    for crowd in ("lone", "sector_wide"):
        t = Tape(gap=-0.05, crowd=crowd, scored={"call": "sell_bull_put", "confidence": 80})
        t.tick(100.0, 0.85, 0.95, n=4)
        t.tick(95.0, 1.5, 0.6, n=6)
        assert _recall_target({"llm": {"call": "sell_bull_put"}}, t.state) == "sell_bear_call"


@pytest.mark.parametrize("prefs,expect", [
    ({"overnight_analyze_all": False}, {"MINE": {"note": 1}}),            # off → own row released
    ({"overnight_analyze_all": True}, {})])
async def test_turning_rq_off_midday_returns_own_rows_to_the_sweep(monkeypatch, prefs, expect):
    wrote, attached = {}, []

    async def _sm(table, *a, **k):
        return [prefs] if table == "simmer_settings" else [
            {"symbol": "MINE", "source": "user", "overrides": {"note": 1, **_OVL}},
            {"symbol": "RQADD", "source": "rq", "overrides": _OVL},
            {"symbol": "PLAIN", "source": "user", "overrides": {}}]
    async def _up(table, row, on_conflict): wrote[row["symbol"]] = row["overrides"]; return True
    async def _att(uid, sym): attached.append(sym)
    monkeypatch.setattr(supabase_admin, "select_many", _sm)
    monkeypatch.setattr(supabase_admin, "upsert_row", _up)
    monkeypatch.setattr(ov, "attach_if_on_roster", _att)
    await ov.sync_user_overlay("u1")
    assert wrote == expect and attached == ([] if expect else ["PLAIN"])


async def test_fanout_guards(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.set_live("sell_bull_put", 80, 600, read_ago=3600)                  # stale read
    assert await sw.overnight_alert_fanout("2026-12-16") == 0
    db.set_live("sell_bull_put", 80, 600)
    db.settings = [{"user_id": "u1", "notify_overnight": False}]
    assert await sw.overnight_alert_fanout("2026-12-16") == 0
    db.settings = []
    for table in ("simmer_alerts", "simmer_watchlist", "simmer_settings"):
        db.fail = {table}                                                # blind → do nothing
        assert await sw.overnight_alert_fanout("2026-12-16") == 0
    db.fail = set()
    db.watch[0]["overrides"] = {}                                        # opted out of RQ
    assert await sw.overnight_alert_fanout("2026-12-16") == 0
    assert db.alerts == []


async def test_every_alert_keeps_its_own_id_and_history(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    for call, conf, held in (("sell_bull_put", 80, 600), ("wait", 30, 200), ("sell_bear_call", 82, 600)):
        db.set_live(call, conf, held)
        await sw.overnight_alert_fanout("2026-12-16")
    assert [(r["id"], r["structure"], r.get("replaces")) for r in db.rows] == [
        ("a0", "sell_bull_put", None), ("a1", "wait", "a0"), ("a2", "sell_bear_call", "a1")]
    assert [bool(r.get("replaced_at")) for r in db.rows] == [True, True, False]


@pytest.mark.parametrize("regular", [True, False])
async def test_half_failed_replacement_never_repeats(monkeypatch, regular):
    """The new alert landed but the old one could not be marked: later checks find it by
    id, finish the marking, and place nothing again."""
    db = FakeDB(None).install(monkeypatch)
    if regular:
        db.alerts = [_ready()]
    else:
        db.set_live("sell_bull_put", 80, 600)
        await sw.overnight_alert_fanout("2026-12-16")
    db.set_live("wait", 30, 600)
    db.fail = {"update"}
    assert await sw.overnight_alert_fanout("2026-12-16") == 1
    for _ in range(3):
        assert await sw.overnight_alert_fanout("2026-12-16") == 0
    assert len(db.rows) == 2
    db.fail = set()
    assert await sw.overnight_alert_fanout("2026-12-16") == 0
    assert [a["state"] for a in db.alerts] == ["exit"]


async def test_every_old_alert_gets_marked_after_a_failed_marking(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.rows = [{"id": i, "user_id": "u1", "symbol": "ARM", "state": "overnight", "score": 80,
                "structure": "sell_bull_put", "acknowledged": False, "payload": {"path": "overnight"}}
               for i in ("o1", "o2")]
    db.set_live("wait", 30, 600)
    db.fail = {"update"}
    assert await sw.overnight_alert_fanout("2026-12-16") == 1
    db.fail = set()
    assert await sw.overnight_alert_fanout("2026-12-16") == 0
    assert [a["state"] for a in db.alerts] == ["exit"] and len(db.rows) == 3
    assert not sw._unmarked_alerts


async def test_placing_the_same_replacement_twice_is_refused_by_id(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.rows = [{"id": "old"}]
    assert await sw._place_alert({"state": "exit"}, ["old"]) is True
    assert await sw._place_alert({"state": "exit"}, ["old"]) is False
    assert len(db.rows) == 2


async def test_alert_write_failure_emails_the_admin_once_an_hour(monkeypatch):
    from app import config, emailer
    from app.config import Settings
    sent = []

    async def _send(to, subject, html, **kw): sent.append((to, subject, html, kw["from_email"])); return True
    monkeypatch.setattr(config, "_cached", Settings(support_email="ops@example.com"))
    monkeypatch.setattr(emailer, "send_email", _send)
    monkeypatch.setattr(emailer, "_admin_email_at", 0.0)
    monkeypatch.setattr(supabase_admin, "last_write_error", "update other_table failed: stale")

    async def _insert(table, row):
        supabase_admin.last_write_error = "insert simmer_alerts failed (500): <boom>"
    monkeypatch.setattr(supabase_admin, "insert_unique", _insert)
    for _ in range(3):
        assert await sw._place_alert({"symbol": "TSLA", "state": "exit"}) is None
    (to, subject, html, sender), = sent
    assert to == "ops@example.com" and "TSLA" in subject and "&lt;boom&gt;" in html
    assert sender == "Facades - Simmer <noreply@facades.trade>"


def test_feed_hides_replaced_alerts(monkeypatch):
    from .test_overnight import _route_client
    asked = {}

    async def _sm(table, select="*", filters=None, **k):
        asked.update(filters)
        return [{"id": "new", "replaces": "old"}, {"id": "old", "replaces": None}, {"id": "other"}]
    monkeypatch.setattr(supabase_admin, "select_many", _sm)
    got = _route_client()[0].get("/simmer/alerts").json()["alerts"]
    assert asked["replaced_at"] == "is.null"
    assert [a["id"] for a in got] == ["new", "other"]             # marking still pending → hidden


async def test_outage_stops_the_overnight_fanout_and_the_next_check_resumes(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.watch = [{"user_id": f"u{i}", "symbol": "ARM", "overrides": _OVL} for i in range(5)]
    db.set_live("sell_bull_put", 80, 0)
    good, tried = db.insert_unique, []

    async def _drops(table, row):
        tried.append(row["user_id"])
        return await good(table, row) if len(tried) <= 2 else None
    monkeypatch.setattr(supabase_admin, "insert_unique", _drops)
    assert await sw.overnight_alert_fanout("2026-12-16") == 2
    assert len(tried) == 3                                                # stopped at once
    monkeypatch.setattr(supabase_admin, "insert_unique", good)
    assert await sw.overnight_alert_fanout("2026-12-16") == 3             # only the rest
    assert sorted(r["user_id"] for r in db.rows) == ["u0", "u1", "u2", "u3", "u4"]


async def test_no_second_wait_and_no_daily_limit(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    for _ in range(5):
        for call, conf in (("sell_bull_put", 80), ("wait", 30)):
            db.set_live(call, conf, 0)                       # the engine just switched
            assert await sw.overnight_alert_fanout("2026-12-16") == 1
    assert len(db.rows) == 10 and len(db.alerts) == 1


async def test_failed_replacement_keeps_the_old_alert(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.set_live("sell_bull_put", 80, 600)
    await sw.overnight_alert_fanout("2026-12-16")
    db.set_live("wait", 30, 200)
    db.fail = {"insert"}
    assert await sw.overnight_alert_fanout("2026-12-16") == 0
    assert [a["state"] for a in db.alerts] == ["overnight"]               # retried next tick
    db.fail = set()
    assert await sw.overnight_alert_fanout("2026-12-16") == 1


# ── added mid-day / weekend display ─────────────────────────────────────────
@pytest.mark.parametrize("prefs,attached", [
    ([], True), ([{"overnight_analyze_all": False}], False),
    ([{"overnight_analyze_all": False, "import_rq_overnight": True}], True), (None, False)])
async def test_midday_add_of_an_rq_name_gets_the_overlay(monkeypatch, prefs, attached):
    calls = []

    async def _row(sym, session): return {"symbol": sym, "gap": -0.04, "dir": "down", "expiration": "e"}
    async def _sm(*a, **k): return prefs
    async def _up(uid, mover, exp): calls.append((uid, mover["symbol"]))
    monkeypatch.setattr(supabase_admin, "get_simmer_overnight_by_symbol", _row)
    monkeypatch.setattr(supabase_admin, "select_many", _sm)
    monkeypatch.setattr(ov, "_upsert_watchlist_rq", _up)
    assert await ov.attach_if_on_roster("u1", "MRVL") is attached
    assert calls == ([("u1", "MRVL")] if attached else [])


@pytest.mark.parametrize("when,session", [
    ((2026, 12, 16, 11, 0), "2026-12-16"), ((2026, 12, 16, 23, 0), "2026-12-16"),
    ((2026, 12, 17, 6, 30), "2026-12-16"), ((2026, 12, 17, 7, 0), "2026-12-17"),
    ((2026, 12, 19, 12, 0), "2026-12-18"), ((2026, 12, 21, 6, 0), "2026-12-18")])
def test_display_session_holds_the_last_roster_until_the_next_import(when, session):
    assert ov.display_session(datetime(*when, tzinfo=ET)) == session


def test_watchlist_route_shows_one_opinion_for_an_rq_row(monkeypatch):
    from .test_overnight import _route_client
    bull = {"symbol": "ARM", "expiration": "2026-12-18", "decision": "ready", "structure": "bull_put"}
    monkeypatch.setitem(sw.state.latest_by_key, "ARM|2026-12-18", bull)
    now = datetime.now(timezone.utc).isoformat()

    async def _sm(*a, **k):
        base = {"symbol": "ARM", "expiration": "2026-12-18", "active": True}
        return [{**base, "id": "1", "overrides": _OVL}, {**base, "id": "2", "overrides": {}}]

    async def _rows(s):
        return [{"symbol": "ARM", "dir": "down", "gap": -0.05, "baseline": PUTS, "verdict": {
            "call": "wait", "live": {"call": "wait", "confidence": 30, "since": now,
                                     "source": "against_last_call", "reasons": ["x"]}}}]

    async def _an(s): return []
    monkeypatch.setattr(supabase_admin, "select_many", _sm)
    monkeypatch.setattr(supabase_admin, "list_simmer_overnight", _rows)
    monkeypatch.setattr(supabase_admin, "list_simmer_overnight_analysis", _an)
    _serves(monkeypatch, "ARM")
    rq, plain = _route_client()[0].get("/simmer/watchlist").json()["watchlist"]
    assert rq["rq_owned"] and not plain["rq_owned"]
    assert rq["readiness"] is None and rq["overnight_call"] == "wait" and rq["overnight_conf"] == 30
    assert plain["readiness"]["structure"] == "bull_put" and plain["overnight_conf"] is None
    _serves(monkeypatch)                          # overnight can't read it → regular card back
    rq, _ = _route_client()[0].get("/simmer/watchlist").json()["watchlist"]
    assert rq["readiness"]["structure"] == "bull_put" and not rq["rq_owned"]


# ── consistency grade + market bias (spec §9) ──────────────────────────────────
from app.simmer_overnight_combiner import _track, biased_call, grade as _grade

_ETZ = __import__("zoneinfo").ZoneInfo("America/New_York")


def _t(h, m):
    return datetime(2026, 12, 18, h, m, tzinfo=_ETZ)


def _st(call, since, spot=100.0, **kw):
    return {"call": call, "confidence": 80, "since": since.isoformat(),
            "read_at": since.isoformat(), "side": {"call": call, "spot": spot, "at": since.isoformat()},
            **kw}


def test_grade_is_new_before_10_and_for_15_minutes():
    assert _grade(_st("sell_bull_put", _t(9, 35)), _t(9, 58)) == "new"
    assert _grade(_st("sell_bull_put", _t(10, 0)), _t(10, 10)) == "new"
    assert _grade(_st("sell_bull_put", _t(9, 35)), _t(10, 1)) == "A"
    assert _grade({"call": "wait"}, _t(11, 0)) is None


def test_grade_b_for_one_flip_a_wobble_or_a_giveback_and_c_for_two_flips():
    base = _st("sell_bull_put", _t(9, 35))
    assert _grade({**base, "flips": 1}, _t(11, 0)) == "B"
    assert _grade({**base, "wobbles": 1}, _t(11, 0)) == "B"
    assert _grade({**base, "giveback_since": _t(10, 50).isoformat()}, _t(11, 0)) == "B"
    assert _grade({**base, "flips": 2}, _t(9, 40)) == "C"            # C shows at once


def test_flips_count_only_leaving_a_sell_call():
    s = _track({"call": "wait"}, _st("sell_bull_put", _t(9, 40)), {"spot_now": 100}, _t(9, 40), _CFG)
    assert s["flips"] == 0                                           # first commitment
    s2 = _track(s, {**_st("wait", _t(10, 0)), "side": {}}, {"spot_now": 99}, _t(10, 0), _CFG)
    assert s2["flips"] == 1
    s3 = _track(s2, {**_st("skip", _t(10, 5)), "side": {}}, {"spot_now": 99}, _t(10, 5), _CFG)
    assert s3["flips"] == 1                                          # wait ↔ skip: not a flip


def test_a_pending_lean_cleared_without_confirming_is_a_wobble():
    held = _st("sell_bull_put", _t(9, 40), pending={"call": "wait", "since": _t(10, 30).isoformat()})
    held["read_at"] = _t(10, 30).isoformat()
    out = _track(held, _st("sell_bull_put", _t(9, 40)), {"spot_now": 101}, _t(10, 33), _CFG)
    assert out["wobbles"] == 1 and out["grade"] == "B"


def test_giveback_tracks_the_best_price_since_the_call():
    st = _track({"call": "wait"}, _st("sell_bull_put", _t(9, 40)), {"spot_now": 100}, _t(9, 40), _CFG)
    for spot, t in ((102, _t(10, 0)), (101.2, _t(10, 30))):
        st = _track(st, _st("sell_bull_put", _t(9, 40)), {"spot_now": spot}, t, _CFG)
    assert st["side"]["best"] == 102 and st["giveback_since"] is None and st["grade"] == "A"
    st = _track(st, _st("sell_bull_put", _t(9, 40)), {"spot_now": 100.9}, _t(10, 40), _CFG)
    assert st["giveback_since"] == _t(10, 40).isoformat() and st["grade"] == "B"
    st = _track(st, _st("sell_bull_put", _t(9, 40)), {"spot_now": 101.8}, _t(10, 50), _CFG)
    assert st["giveback_since"] is None                              # recovered


_CFG = {**cb.DRIFT_DEFAULTS, **cb.MEMORY_DEFAULTS}


def test_from_10_any_against_bias_blocks_a_new_entry():
    live = {"call": "sell_bear_call", "confidence": 80}
    assert biased_call(live, "bullish", _t(9, 59), None)[0] == "sell_bear_call"     # before 10
    for b in ("bullish", "mild_bullish"):
        call, _, why = biased_call(live, b, _t(10, 0), None)
        assert call == "wait" and "bullish" in why
    for b in ("neutral", "bearish", "mild_bearish", None):                           # not against
        assert biased_call(live, b, _t(10, 5), None)[0] == "sell_bear_call"


def test_a_held_call_against_the_bias_is_kept_unless_manual_and_given_back():
    live = {"call": "sell_bear_call", "confidence": 80, "giveback_since": _t(11, 0).isoformat()}
    # auto (no early close): held, even with the give-back
    assert biased_call(live, "bullish", _t(11, 30), "sell_bear_call")[0] == "sell_bear_call"
    # manual: closed once the give-back held 3 min, not before
    assert biased_call(live, "mild_bullish", _t(11, 2), "sell_bear_call", True)[0] == "sell_bear_call"
    call, _, why = biased_call(live, "mild_bullish", _t(11, 3), "sell_bear_call", True)
    assert call == "wait" and "gave back" in why
    # and kept out while the give-back lasts; back once it recovers and the bias allows
    assert biased_call(live, "neutral", _t(11, 6), None, True)[0] == "sell_bear_call"
    assert biased_call({**live, "giveback_since": None}, "bullish", _t(12, 0),
                       "sell_bear_call", True)[0] == "sell_bear_call"


def test_a_blocked_call_goes_in_once_the_bias_turns_neutral_or_its_way():
    live = {"call": "sell_bull_put", "confidence": 80}
    assert biased_call(live, "mild_bearish", _t(10, 30), None)[0] == "wait"
    assert biased_call(live, "neutral", _t(10, 45), None)[0] == "sell_bull_put"
    assert biased_call(live, "mild_bullish", _t(10, 45), None)[0] == "sell_bull_put"


async def test_a_failed_bias_read_still_sends_the_engine_call(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.set_live("sell_bull_put", 80, 600)
    db.fail = {"simmer_market_bias"}
    assert await sw.overnight_alert_fanout("2026-12-16") == 1
    assert db.rows[0]["structure"] == "sell_bull_put" and db.rows[0]["payload"]["bias"] is None


async def test_the_alert_carries_the_grade_and_the_users_bias(monkeypatch):
    db = FakeDB(None).install(monkeypatch)
    db.set_live("sell_bull_put", 80, 600)
    db.row["verdict"]["live"]["grade"] = "A"
    uid = db.watch[0]["user_id"]
    db.biases = [{"user_id": uid, "enabled": True, "mode": "manual", "bias": "mild_bullish"}]
    await sw.overnight_alert_fanout("2026-12-16")
    p = db.rows[0]["payload"]
    assert (p["grade"], p["bias"], p["bias_mode"], p["bias_source"]) == ("A", "mild_bullish", "manual", None)


def test_giveback_is_tracked_with_drift_off():
    cfg = {**_CFG, "enabled": False}
    st = _track({"call": "wait"}, _st("sell_bull_put", _t(9, 40)), {"spot_now": 100}, _t(9, 40), cfg)
    for spot, t in ((102, _t(10, 0)), (100.9, _t(10, 40))):
        # drift off: every check rebuilds `side` from the current spot and a new stamp
        fresh = {**_st("sell_bull_put", _t(9, 40)), "side": {"call": "sell_bull_put",
                                                             "spot": spot, "at": t.isoformat()}}
        st = _track(st, fresh, {"spot_now": spot}, t, cfg)
    assert st["side"]["best"] == 102 and st["giveback_since"] == _t(10, 40).isoformat()


def test_a_missing_since_is_not_read_as_just_now():
    assert _grade({"call": "sell_bull_put", "since": None}, _t(11, 0)) == "A"


def test_the_grade_a_call_had_is_kept_when_the_engine_leaves_it():
    from app import simmer_overnight_combiner as c
    now = datetime(2026, 12, 22, 11, 0, tzinfo=c.datetime.now().astimezone().tzinfo)
    prev = {"call": "sell_bull_put", "grade": "B", "flips": 0}
    left = c._track(prev, {"call": "wait"}, {}, now, {**c.DRIFT_DEFAULTS, **c.MEMORY_DEFAULTS})
    assert left["grade"] is None and c.held_grade(left, "sell_bull_put") == "B"
    assert c.held_grade(left, "sell_bear_call") is None
    assert c.held_grade({"call": "sell_bull_put", "grade": "A"}, "sell_bull_put") == "A"
