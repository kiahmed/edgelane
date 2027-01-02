"""A trial trade as an alert on the admin's dashboard (owner, 2026-12-26). What matters:
the admin gets it, nobody else does, and no other alert in the table is ever read,
replaced or cleared by it — nor it by the sell-side engine."""
from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.path_a.listen import settings as LS
from app.path_a.listen.settings import DEFAULTS
from app.path_a.listen.trial_alerts import (ALERT_STATE, CLEAR_RETRY_S, TABLE, TrialAlerts,
                                            alert_row, alerting)
from tests.path_a.listen import test_paper_stage2 as T

NOW = T.et(2026, 12, 28, 10, 31)
ADMIN, OTHER = "11111111-aaaa", "22222222-bbbb"
RES = {"booked": 1, "entry": 2.5, "trades": ["test-1"],
       "contract": {"strike": 135.0, "side": "call", "expiration": "2026-12-31"}}


def _match(row: dict, filters: dict) -> bool:
    """PostgREST's operators, as far as this table's callers use them."""
    for k, f in filters.items():
        v = row.get(k)
        if f == "is.null":
            ok = v is None
        elif f.startswith("eq."):
            ok = str(v) == f[3:]
        elif f.startswith("in.("):
            ok = str(v) in f[4:-1].split(",")
        elif f.startswith("lt."):
            ok = v is not None and str(v) < f[3:]
        else:
            raise AssertionError(f"unexpected filter {k}={f}")
        if not ok:
            return False
    return True


class Db:
    def __init__(self, rows=()):
        self.rows: list[dict] = [dict(r) for r in rows]
        self.n = 0
        self.fail: set[str] = set()
        self.calls: list[tuple] = []
        self.clock = lambda: NOW
        self.gate = None                              # an Event: the database is slow

    async def select_many(self, table, select="*", filters=None, order=None, limit=None, **kw):
        self.calls.append(("select", table, dict(filters or {})))
        if self.gate is not None:
            await self.gate.wait()
        if "select" in self.fail:
            return None
        out = [r for r in self.rows if _match(r, filters or {})]
        return sorted(out, key=lambda r: r["created_at"], reverse=True)

    async def insert_unique(self, table, row):
        self.calls.append(("insert", table, dict(row)))
        if "insert" in self.fail:
            return None
        if "insert_raises" in self.fail:
            raise RuntimeError("row refused")
        rep = row.get("replaces")
        if rep and any(r.get("replaces") == rep for r in self.rows):
            return False                              # the unique index on ``replaces``
        self.n += 1
        self.rows.append({"acknowledged": False, "replaces": None,
                          "replaced_at": None, **row, "id": f"t{self.n}",
                          "created_at": self.clock().astimezone(timezone.utc)
                          .strftime("%Y-%m-%dT%H:%M:%SZ") + f"{self.n:04d}"})
        return True

    async def update_rows(self, table, filters, values):
        self.calls.append(("update", table, dict(filters)))
        if "update" in self.fail:
            return False
        for r in self.rows:
            if _match(r, filters):
                r.update(values)
        return True

    async def delete_rows(self, table, filters):
        self.calls.append(("delete", table, dict(filters)))
        if "delete" in self.fail:
            return False
        self.rows = [r for r in self.rows if not _match(r, filters)]
        return True


def other(id_, user, symbol, state, created="2026-12-28T14:00:00Z", **kw):
    """A row of the sell-side engine's (ready / exit / overnight)."""
    return {"id": id_, "user_id": user, "symbol": symbol, "state": state,
            "expiration": "2027-01-15", "score": 74, "structure": "bull_put",
            "payload": {"path": "overnight"} if state == "overnight" else {},
            "acknowledged": False, "replaces": None, "replaced_at": None,
            "created_at": created, **kw}


def make(db=None, admins=(ADMIN,), enabled=True, clock=None):
    db = db or Db()
    t = [NOW]
    db.clock = lambda: t[0]
    a = TrialAlerts(db, lambda: admins, enabled=lambda: enabled, clock=lambda: t[0])
    return a, db, t


def feed(db, user, unacked=False):
    """What GET /simmer/alerts shows that user (routes/simmer.py)."""
    rows = [r for r in db.rows if r["user_id"] == user and r["replaced_at"] is None
            and (not unacked or not r["acknowledged"])]
    taken = {r["replaces"] for r in rows if r.get("replaces")}
    return [r for r in sorted(rows, key=lambda r: r["created_at"], reverse=True)
            if r["id"] not in taken]


async def test_a_booked_trial_trade_is_an_alert_for_the_admin_only():
    a, db, _ = make(admins=(ADMIN, " ", ADMIN))
    assert await a.fire("window", "nvda", "up", RES, item_id="item9") == 1
    (row,) = db.rows
    assert (row["user_id"], row["symbol"], row["state"]) == (ADMIN, "NVDA", "trial")
    assert (row["expiration"], row["score"], row["structure"]) == ("2026-12-31", 0, None)
    p = row["payload"]
    assert p == {"path": "news_trial", "label": "window", "direction": "up", "side": "call",
                 "strike": 135.0, "expiration": "2026-12-31", "entry": 2.5,
                 "item_id": "item9", "fired_at": NOW.astimezone(timezone.utc).isoformat()}
    assert [r["id"] for r in feed(db, ADMIN)] == ["t1"] and feed(db, OTHER) == []
    assert a.health() == {"state": "on", "admins": 1, "sent": 1, "failed": 0,
                          "last_error": None, "cleared_for": None}
    # no headline text, gist, threshold, model or cost goes into the row
    row2 = alert_row(ADMIN, "options", "TSLA", "down", {"booked": 1, "gist": "secret",
                     "reason": "x", "exits": ["SL 30%"]}, NOW)
    assert "secret" not in str(row2) and row2["payload"]["side"] == "put"
    assert row2["expiration"] == "2026-12-28"         # no contract: today (the column is not null)


async def test_a_newer_trial_on_the_same_ticker_takes_the_alerts_place():
    a, db, t = make()
    await a.fire("window", "NVDA", "up", RES)
    t[0] = NOW + timedelta(minutes=40)
    await a.fire("options", "NVDA", "down", RES)
    t[0] = NOW + timedelta(minutes=50)
    await a.fire("own_story", "TSLA", "up", RES)
    first, second, tsla = db.rows
    assert second["replaces"] == first["id"] and first["replaced_at"] is not None
    assert second["replaced_at"] is None and tsla["replaces"] is None
    assert [(r["symbol"], r["payload"]["label"]) for r in feed(db, ADMIN)] == [
        ("TSLA", "own_story"), ("NVDA", "options")]
    # acknowledged, then a third: the new one is unread again; history stays in the table
    second["acknowledged"] = True
    t[0] = NOW + timedelta(minutes=70)
    await a.fire("window", "NVDA", "up", RES)
    third = db.rows[-1]
    assert third["replaces"] == second["id"] and third["acknowledged"] is False
    assert [r["id"] for r in feed(db, ADMIN, unacked=True)] == [third["id"], tsla["id"]]
    assert len(db.rows) == 4 and a.sent == 4 and a.failed == 0


async def test_it_never_reads_replaces_or_clears_another_kind_of_alert():
    mine = [other("b1", ADMIN, "NVDA", "ready"), other("b2", ADMIN, "NVDA", "exit"),
            other("b3", ADMIN, "NVDA", "overnight", created="2026-12-27T12:00:00Z"),
            other("b4", OTHER, "NVDA", "ready"),
            other("b5", ADMIN, "NVDA", "ready", created="2026-12-20T12:00:00Z",
                  replaced_at="2026-12-21T12:00:00Z")]
    a, db, t = make(Db(mine))
    before = [dict(r) for r in db.rows]
    await a.fire("window", "NVDA", "up", RES)
    t[0] = NOW + timedelta(minutes=30)
    await a.fire("options", "NVDA", "up", RES)
    assert await a.clear(date(2026, 12, 29)) is True          # the next morning
    assert db.rows == before                                   # every one of them, untouched
    # and every statement this module sent names its own state
    for kind, table, f in db.calls:
        assert table == TABLE == "simmer_alerts"
        state = f.get("state") if kind != "insert" else f"eq.{f['state']}"
        assert state == f"eq.{ALERT_STATE}" == "eq.trial", (kind, f)
    # the two alerts of ours never pointed at one of theirs
    assert not [c for c in db.calls if c[0] == "insert" and str(c[2].get("replaces", "")).startswith("b")]


def test_the_sell_side_engine_only_ever_reads_its_own_states():
    """Its queries on this table all name ready / exit / overnight (or act on ids it read
    that way), so a ``trial`` row is invisible to it. If a state-less query is ever added
    there, this fails — and the trial alerts need their own look."""
    src = (Path(__file__).resolve().parents[3] / "app" / "simmer_watcher.py").read_text()
    assert ALERT_STATE not in re.findall(r'"state": "(?:eq\.|in\.\()([a-z_,]+)', src)
    lines = src.splitlines()
    checked = 0
    for i, line in enumerate(lines):
        if '"simmer_alerts"' not in line:
            continue
        call = "\n".join(lines[max(0, i - 5):i + 5])
        if "select_many" in call or "delete_rows" in call:
            checked += 1
            assert '"state"' in call or "**old" in call or "{**filters" in call, call
        elif "update_rows" in call:
            assert '"id": f"eq.' in call or "{**filters" in call, call
    assert checked >= 6
    # the daily clear there names its states too
    assert '{"state": "eq.overnight"}' in src and '{"state": "eq.exit", "payload->>path"' in src
    # and it marks rows replaced only by id
    assert set(re.findall(r"await _mark_replaced\((.*)\)", src)) == {
        """{"id": f"in.({','.join(ids)})"}""", """{"id": f"in.({','.join(unmarked)})"}"""}


async def test_yesterdays_trial_alerts_go_at_the_start_of_the_day_and_only_those():
    old = dict(other("o1", ADMIN, "NVDA", "trial", created="2026-12-28T20:00:00Z"))
    evening = dict(other("o2", ADMIN, "TSLA", "trial", created="2026-12-29T03:30:00Z"))
    today = dict(other("o3", ADMIN, "AMD", "trial", created="2026-12-29T12:10:00Z"))
    keep = other("b1", ADMIN, "NVDA", "overnight", created="2026-12-28T12:00:00Z")
    a, db, _ = make(Db([old, evening, today, keep]))
    assert await a.clear(date(2026, 12, 29)) is True
    # ET midnight is 05:00 UTC: 03:30 UTC is still yesterday in New York
    assert [r["id"] for r in db.rows] == ["o3", "b1"]
    (d,) = [c for c in db.calls if c[0] == "delete"]
    assert d[2] == {"state": "eq.trial", "created_at": "lt.2026-12-29T05:00:00Z"}
    assert await a.clear(date(2026, 12, 29)) is None and len(db.calls) == 1   # once a day
    assert a.health()["cleared_for"] == "2026-12-29"


async def test_a_morning_clear_that_fails_is_tried_again_and_its_fault_stays_until_then():
    """Review 2026-12-26, MEDIUM 1."""
    old = other("o1", ADMIN, "NVDA", "trial", created="2026-12-27T20:00:00Z")
    a, db, t = make(Db([old]))
    db.fail.add("delete")
    day = date(2026, 12, 28)
    assert a.clear_due(day) is True
    assert await a.clear(day) is False and a.failed == 1 and a.cleared_for is None
    assert a.health()["state"] == "failing" and "could not be cleared" in a.health()["last_error"]
    # not hammered: nothing more is tried inside the minute
    assert a.clear_due(day) is False and await a.clear(day) is None
    assert len([c for c in db.calls if c[0] == "delete"]) == 1
    # an alert that is written meanwhile does not hide the fault
    db.fail.clear()
    assert await a.fire("window", "TSLA", "up", RES) == 1
    assert a.health()["state"] == "failing" and "could not be cleared" in a.health()["last_error"]
    # a minute on it is tried again, works, and only then the fault goes
    t[0] = NOW + timedelta(seconds=CLEAR_RETRY_S + 1)
    assert a.clear_due(day) is True and await a.clear(day) is True
    assert [r["symbol"] for r in db.rows] == ["TSLA"] and a.cleared_for == day
    assert a.health()["state"] == "on" and a.health()["last_error"] is None
    assert a.clear_due(day) is False

    class Boom(Db):
        async def delete_rows(self, table, filters):
            raise RuntimeError("down")
    a, db, _ = make(Boom())
    assert await a.clear(day) is False and "RuntimeError" in a.health()["last_error"]


async def test_the_service_keeps_asking_until_the_clear_has_worked():
    from tests.path_a.listen.test_batch7 import ON, make_svc, tick
    clock = T.Clock(T.et(2026, 12, 22, 10, 30))
    a = TrialAlerts(Db([other("o1", ADMIN, "NVDA", "trial", created="2026-12-21T20:00:00Z"),
                        other("b1", ADMIN, "NVDA", "ready", created="2026-12-21T20:00:00Z")]),
                    lambda: (ADMIN,), clock=clock)
    db = a.db
    db.fail.add("delete")
    svc, state, _, _ = make_svc(clock, settings=ON)
    svc.parts.trial_alerts = a
    svc.parts.trial_traders = {"window": object()}
    await svc.step()
    await tick(3)
    assert len(db.rows) == 2 and svc.snapshot()["trial"]["alerts"]["state"] == "failing"
    for _ in range(3):                                # the day is under way: more steps
        state.mono += 1.0
        await svc.step()
        await tick(3)
    assert len([c for c in db.calls if c[0] == "delete"]) == 1     # once a minute, not per step
    db.fail.clear()
    clock.t += timedelta(seconds=CLEAR_RETRY_S + 1)
    state.mono += 1.0
    await svc.step()
    await tick(3)
    assert [r["id"] for r in db.rows] == ["b1"] and a.cleared_for == date(2026, 12, 22)
    assert svc.snapshot()["trial"]["alerts"]["state"] == "on"
    state.mono += 1.0
    await svc.step()
    await tick(3)
    assert len([c for c in db.calls if c[0] == "delete"]) == 2     # done for the day
    await svc.shutdown()


async def test_a_slow_alert_never_holds_up_the_booking_or_its_same_move_memory():
    """Review 2026-12-26, MEDIUM 2: the trial records its trade (the step, the same-move
    memory) only after ``on_trial`` returns — so the alert must not be waited for."""
    from tests.path_a.listen import test_trial as TT
    from tests.path_a.listen.fakes_analyst import FakeLLM, verdict
    alerts, db, _ = make()
    db.gate = asyncio.Event()                         # the database does not answer
    book = TT.Calls()
    a, clock, _ = TT.make(FakeLLM(verdict()), TT.two_moves(), trial=alerting(book, alerts),
                          options=TT.neutral_options(), settings=TT.NO_WINDOW)
    first = await TT.run(a, TT.headline())
    assert first.step("trial").ok is True and len(a._trials.fires["options"]) == 1
    assert len(alerts._tasks) == 1 and not db.rows    # the alert is still being written
    clock.t = TT.HEARD + timedelta(minutes=12)
    a.story._lines[0].line.live = False
    second = await TT.run(a, TT.headline(clock.t, "Tesla is awarded a second, unrelated order"))
    assert len(book.calls) == 1                       # no duplicate trade on the same move
    assert second.step("trial").data["same_move_of"] == first.id
    await a.stop()                                    # the analyst stops: the alert goes on
    assert len(alerts._tasks) == 1
    db.gate.set()
    await alerts.drain()
    assert [r["symbol"] for r in db.rows] == ["TSLA"] and alerts.sent == 1 and not alerts._tasks
    # an alert that is cancelled or cannot even start leaves the booking's answer alone
    alerts2, db2, _ = make()
    db2.gate = asyncio.Event()
    on_trial = alerting(TT.Calls(), alerts2)
    res = await on_trial("window", "NVDA", "up", item_id="i1")
    assert res == {"booked": 1, "entry": 2.5}
    (task,) = alerts2._tasks
    task.cancel()
    await alerts2.drain()
    assert not db2.rows and not alerts2._tasks
    alerts2.fire_soon = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    assert (await on_trial("window", "NVDA", "up"))["booked"] == 1
    # nothing booked → no alert; no alerts object → the plain booking
    quiet, dbq, _ = make()
    none = alerting(TT.Calls({"booked": 0, "reason": "limit reached"}), quiet)
    assert (await none("window", "NVDA", "up"))["booked"] == 0 and not quiet._tasks
    assert (await alerting(TT.Calls(), None)("window", "NVDA", "up"))["booked"] == 1


async def test_two_trades_at_the_same_moment_leave_one_current_alert():
    a, db, _ = make()
    await a.fire("window", "NVDA", "up", RES)
    t1 = a.fire_soon("options", "NVDA", "up", RES)
    t2 = a.fire_soon("own_story", "NVDA", "down", RES)
    await a.drain()
    assert t1.result() == 1 and t2.result() == 1
    current = [r for r in db.rows if r["replaced_at"] is None]
    assert len(current) == 1 and len(feed(db, ADMIN)) == 1 and len(db.rows) == 3
    assert db.rows[2]["replaces"] == db.rows[1]["id"] and db.rows[1]["replaces"] == db.rows[0]["id"]


async def test_a_failure_never_leaves_the_alerts_and_is_shown():
    for fault, why in (("select", "could not be read"), ("insert", "could not be written"),
                       ("insert_raises", "RuntimeError")):
        a, db, _ = make()
        db.fail.add(fault)
        assert await a.fire("window", "NVDA", "up", RES) == 0
        h = a.health()
        assert h["state"] == "failing" and why in h["last_error"] and h["failed"] == 1
        assert not db.rows
        db.fail.clear()
        assert await a.fire("window", "NVDA", "up", RES) == 1     # and it recovers
        assert a.health()["state"] == "on" and a.health()["last_error"] is None
    # the earlier alert could not be marked: the new one still stands, the feed hides the
    # old one through ``replaces``, and the fault is shown
    a, db, t = make()
    await a.fire("window", "NVDA", "up", RES)
    db.fail.add("update")
    t[0] = NOW + timedelta(minutes=30)
    assert await a.fire("options", "NVDA", "up", RES) == 1
    assert [r["payload"]["label"] for r in feed(db, ADMIN)] == ["options"]
    assert "marked replaced" in a.health()["last_error"]
    # that alert was replaced a moment ago by another write: a plain new alert
    db.fail.clear()
    db.rows[0]["replaced_at"] = None
    db.rows.append({**db.rows[0], "id": "x9", "replaces": db.rows[0]["id"], "replaced_at": "z",
                    "created_at": "2026-12-28T10:00:00Z"})
    t[0] = NOW + timedelta(minutes=45)
    assert await a.fire("own_story", "NVDA", "up", RES) == 1
    assert db.rows[-1]["payload"]["label"] == "own_story"


async def test_nobody_to_alert_is_a_fault_and_the_switch_is_not():
    a, db, _ = make(admins=())
    assert await a.fire("window", "NVDA", "up", RES) == 0 and not db.calls
    assert a.health()["state"] == "no admin user set" and "nobody to alert" in a.health()["last_error"]
    a, db, _ = make(enabled=False)
    assert await a.fire("window", "NVDA", "up", RES) == 0 and not db.calls
    assert a.health()["state"] == "off" and a.failed == 0

    def boom():
        raise RuntimeError("settings")
    a = TrialAlerts(Db(), boom)
    assert await a.fire("window", "NVDA", "up", RES) == 0       # never raises


def test_the_switch_is_a_setting():
    assert DEFAULTS.trial.alerts is True
    s, w = LS.parse({"enabled": True, "trial": {"alerts": False}})
    assert s.trial.alerts is False and s.trial.enabled and not w
    s, w = LS.parse({"enabled": True, "trial": {"alerts": "no"}})
    assert s.trial.alerts is False and len(w) == 1


async def test_the_service_alerts_on_a_booked_trial_only_and_clears_each_morning():
    import inspect
    from app.path_a.listen import service
    from tests.path_a.listen.test_batch7 import ON, make_svc, tick
    src = inspect.getsource(service.build_listen)
    assert "on_trial=alerting(on_trial, trial_alerts) if trial_traders else None" in src
    assert "trial_alerts=trial_alerts" in src and "simmer_admin_user_ids" in src

    clock = T.Clock(T.et(2026, 12, 22, 10, 30))
    a, db, _ = make(Db([other("o1", ADMIN, "NVDA", "trial", created="2026-12-21T20:00:00Z"),
                        other("b1", ADMIN, "NVDA", "ready", created="2026-12-21T20:00:00Z")]))
    svc, state, _, _ = make_svc(clock, settings=ON)
    svc.parts.trial_alerts = a
    svc.parts.trial_traders = {"window": object()}
    await svc.step()
    await tick(3)
    assert [r["id"] for r in db.rows] == ["b1"] and a.cleared_for == date(2026, 12, 22)
    assert svc.snapshot()["trial"]["alerts"]["state"] == "on"
    await svc.shutdown()
