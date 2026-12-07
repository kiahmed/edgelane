"""Manager — count once (§8.5 de-dup), confidence on wait / done, wait reasons.

Live 2026-12-07: SPX between two levels, no level event, call 'wait' — yet
p_down 0.9998 / confidence 0.9998, because net DEX positive (dex_skew, w 0.15)
was re-posted and summed into ℓ every tick: ℓ → w/(1−λ) ≈ 10.
"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from level_engine import state_machine as sm
from level_engine.brain import WEIGHTS, Evidence
from level_engine.brain.board import EvidenceLedger, identity
from level_engine.brain.manager import px
from level_engine.brain.watchers import Watcher
from level_engine.read_api import stale_reason

from ._brain_sim import CFG, LEVELS, Sim, bias, drift, reclaim_upper

ON = replace(CFG, thesis_lock=True, open_wait=True)


# ---- the ledger ----
def test_ledger_counts_once_then_only_real_changes():
    led = EvidenceLedger(eps=0.05)
    e = lambda w, kind="dex_skew", **d: Evidence("derivatives", "down", w, kind, d)
    assert led.contribution(e(0.15)) == 0.15                     # new → its weight
    led.commit([(e(0.15), 0.15)], {identity(e(0.15))})
    assert led.contribution(e(0.15)) == 0.0                      # re-post → nothing
    assert led.contribution(e(0.18)) == 0.0                      # |Δw| ≤ eps → nothing
    assert led.contribution(e(0.30)) == pytest.approx(0.15)      # bigger change → Δw only
    assert led.contribution(e(-0.02)) == pytest.approx(-0.17)    # sign flip → Δw (total = w)
    assert led.contribution(e(0.30), repass=True) == 0.0         # wider view of a known fact
    led.commit([(e(0.18), 0.0)], {identity(e(0.18))})            # uncounted: ref kept
    assert led.refs[identity(e(0.15))] == 0.15
    led.commit([], set())                                        # not posted → forgotten
    assert led.contribution(e(0.15)) == 0.15                     # comes back → counts again
    # the detail key tells facts apart: another wall is a new fact
    w1 = Evidence("derivatives", "up", 0.3, "wall_pull", {"wall": "put", "strike": 7020.0})
    w2 = Evidence("derivatives", "up", 0.3, "wall_pull", {"wall": "put", "strike": 7025.0})
    assert identity(w1) != identity(w2)
    led.commit([(w1, 0.3)], {identity(w1)})
    assert led.contribution(w2, repass=True) == 0.3              # new in a re-pass → counts


# ---- the live saturation ----
def _static_dex(monkeypatch, n=60, no_ledger=False):
    """Only a static derivatives signal on the board: net DEX positive (dex_skew
    → down), no flow / walls / premium, watchers silenced, price flat between L
    and U — no level event (lean none)."""
    monkeypatch.setattr(Watcher, "run", lambda self, ctx, board, window_min, pass_no: [])
    if no_ledger:                                    # the old per-tick sum
        monkeypatch.setattr(EvidenceLedger, "contribution",
                            lambda self, ev, repass=False: ev.weight)
    s = Sim(bias_dict=bias(net_dex=1e6))
    s.stay(7010.0, n * CFG.tick_sec)
    return s


def test_old_per_tick_sum_saturates_on_a_static_signal(monkeypatch):
    s = _static_dex(monkeypatch, no_ledger=True)
    assert s.last.decision["p"]["down"] > 0.95                   # the bug, reproduced


def test_static_dex_skew_stays_moderate_and_wait_has_no_confidence(monkeypatch):
    s = _static_dex(monkeypatch)
    assert len(s.outs) == 60 and set(s.calls()) == {"wait"}
    assert all(o.decision["lean"] == "none" for o in s.outs)
    assert max(o.decision["p"]["down"] for o in s.outs) < 0.8
    assert all(o.decision["confidence"] is None and o.belief["confidence"] is None
               for o in s.outs)
    dex = s.evidence(kind="dex_skew")
    assert len(dex) >= 60                                        # still posted every tick …
    assert [e["detail"]["counted"] for e in dex].count(True) == 1  # … counted once
    assert s.last.belief["logodds"]["down"] < WEIGHTS["dex_skew"]  # and decaying
    m = re.search(r"down \+([\d.]+) derivatives/dex_skew", s.last.belief["trace"])
    assert m and float(m.group(1)) <= WEIGHTS["dex_skew"]        # Drivers = what was applied
    assert s.last.decision["reason"] == "between L 7,000 and U 7,020 — no level tested yet"


def test_rows_mark_what_moved_logodds():
    s = Sim(bias_dict=bias(net_dex=1e6))
    s.stay(7010.0, 200)
    for o in s.outs:
        for e in o.evidence:
            d = e["detail"]
            assert isinstance(d["counted"], bool) and "weight_applied" in d
            if e["kind"] != "lean":
                assert d["counted"] == (d["weight_applied"] != 0)
    first, later = s.outs[0], s.outs[5]
    assert any(e["kind"] == "dex_skew" and e["detail"]["counted"] for e in first.evidence)
    assert not any(e["kind"] == "dex_skew" and e["detail"]["counted"] for e in later.evidence)


# ---- events still move beliefs ----
def test_level_events_still_count_when_they_happen():
    s = Sim()
    reclaim_upper(s, hold_sec=660)
    assert s.state("U") == sm.HELD_UP
    held = [o for o in s.outs if any(e["kind"] == "hold" and e["detail"]["state"] == sm.HELD_UP
                                     and e["detail"]["counted"] for e in o.evidence)]
    assert held                                                   # held_up is a new fact
    e = next(e for e in held[0].evidence if e["kind"] == "hold" and e["detail"]["counted"])
    assert e["detail"]["weight_applied"] == pytest.approx(WEIGHTS["hold_max"])
    holds = [e for o in s.outs for e in o.evidence if e["kind"] == "hold"
             and e["detail"]["state"] == sm.HELD_UP and e["pass"] == 0]
    assert sum(x["detail"]["counted"] for x in holds) == 1        # not every tick after
    assert s.last.decision["call"] == "up" and s.last.decision["confidence"] > 0.5

    z = Sim()                                                     # contested: +0.6 once
    z.run(drift(7010.0, 10))
    z.run([7014, 7017, 7019, 7023, 7024, 7020, 7016, 7015, 7019, 7023, 7024])
    z.stay(7023, 300)
    assert z.state("U") == sm.CONTESTED
    c = [e for o in z.outs for e in o.evidence if e["kind"] == "contested"]
    assert len(c) > 10 and [e["detail"]["weight_applied"] for e in c if e["detail"]["counted"]] \
        == [WEIGHTS["contested"]]
    assert z.last.decision["call"] == "range"


def test_restart_rebuilds_the_ledger():
    s = Sim(bias_dict=bias(net_dex=1e6))
    s.stay(7010.0, 200)
    t = Sim(bias_dict=bias(net_dex=1e6))
    t.mem, t.m, t.ts, t.prev = s.mem, s.m, s.ts, s.prev           # a new process, same day
    o = t.tick(7010.0)
    dex = [e for e in o.evidence if e["kind"] == "dex_skew" and e["pass"] == 0]
    assert dex and not dex[0]["detail"]["counted"]               # not re-added after restart


# ---- wait / done reasons ----
def _reason(s):
    return s.last.decision["reason"]


def test_reason_between_testing_in_band():
    s = Sim(cfg=ON)
    s.run(drift(7010.0, 6))
    assert _reason(s) == "between L 7,000 and U 7,020 — no level tested yet"
    s.run([7012, 7014, 7016])
    assert s.state("U") == sm.TESTING
    assert _reason(s) == "testing U 7,020 — waiting for a cross and hold"
    s.run([7018, 7019.5])
    assert s.last.decision["zone"]["kind"] == "in_band"
    assert _reason(s) == "inside U 7,020 band — waiting for a break or hold"


def test_reason_crossed_pending_hold():
    s = Sim(cfg=ON)
    s.run(drift(7010.0, 6))
    s.run([7012, 7014, 7016, 7018, 7019])
    s.tick(7023)
    s.ramp(7023, 7026, 200)
    assert s.state("U") == sm.CROSSED_UP and s.last.decision["call"] == "wait"
    assert _reason(s) == "crossed above U 7,020 — waiting for a hold (3 of 10 min)"


def test_reason_contested_wait():
    # an undecisive margin keeps it on wait (a contested lean now calls range at once)
    s = Sim(cfg=replace(ON, decide_margin=0.95))
    s.run(drift(7010.0, 10))
    s.run([7014, 7017, 7019, 7023, 7024, 7020, 7016, 7015, 7019, 7023, 7024])
    waits = [o.decision for o in s.outs
             if o.decision["lean"] == "range" and o.decision["call"] == "wait"]
    assert waits and all(d["reason"].startswith("U 7,020 contested — chop around it; ")
                         for d in waits)


def test_reason_done_above_and_below_all_levels():
    s = Sim()
    reclaim_upper(s)
    s.ramp(7028, 7050, 300)
    s.stay(7050, 60)
    d = s.last.decision
    assert d["call"] == "done" and d["confidence"] is None
    assert d["reason"] == "above all levels (Y 7,040) — done for the day"
    b = Sim()
    b.run(drift(6990.0, 5))
    b.ramp(6990, 6960, 200)
    b.stay(6960, 60)
    assert b.last.decision["call"] == "done"
    assert _reason(b) == "below all levels (W 6,980) — done for the day"


def test_reason_no_levels():
    s = Sim(levels=())
    s.stay(7010.0, 60)
    d = s.last.decision
    assert d["call"] == "wait" and d["confidence"] is None
    assert d["reason"] == "no levels entered for today"


def test_reason_on_a_call_is_still_the_top_driver():
    s = Sim()
    reclaim_upper(s)
    d = s.last.decision
    assert d["call"] == "up" and d["confidence"] == pytest.approx(d["p"]["up"], abs=1e-6)
    assert d["reason"] in s.last.belief["trace"]


def test_price_format():
    assert px(7231) == "7,231" and px(7267.0) == "7,267"
    assert px(7266.5) == "7,266.50" and px(7267.25) == "7,267.25"


def test_feed_stale_reason():
    ts = datetime(2026, 12, 7, 15, 12, tzinfo=timezone.utc)
    wait = {"call": "wait", "reason": "between …"}
    st = {"feed": "stale", "session": "open", "last_tick_at": ts}
    assert stale_reason(wait, st)["reason"] == "feed stale — no new tick since 10:12 ET"
    assert wait["reason"] == "between …"                         # not mutated
    up = {"call": "up", "reason": "lean up"}
    assert stale_reason(up, st) is up                            # a call keeps its reason
    assert stale_reason(wait, {**st, "feed": "ok"}) is wait
    assert stale_reason(wait, {**st, "session": "closed"}) is wait
    assert stale_reason(None, st) is None
