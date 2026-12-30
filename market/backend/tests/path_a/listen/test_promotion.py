"""The bar a test rule is judged by (spec §18.35, part a): counted from the stored test
trades, recorded once, shown to the admin. Fake database and inbox — no network."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from app.path_a.listen import promotion as P
from app.path_a.listen.settings import DEFAULTS, PromotionSettings, parse

D0 = date(2027, 1, 4)
TICKERS = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH", "III", "JJJ"]


def trade(n, day, pct, *, ticker=None, ledger="listen_test", hour=15, minute=None, status="closed",
          direction="up", net=True):
    """One $100 test trade (1 contract at $1.00): a net of $20 is +20 %."""
    minute = n % 50 if minute is None else minute
    opened = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)
    return {"trade_id": f"t{n:05d}", "account_key": ledger, "ticker": ticker or TICKERS[n % 10],
            "status": status, "opened_at": opened.isoformat(),
            "closed_at": None if status == "open" else
            datetime(day.year, day.month, day.day, 20, 55, tzinfo=timezone.utc).isoformat(),
            "entry_premium": 1.0, "contracts": 1, "trading_day": day.isoformat(),
            "detail": {"direction": direction, **({"net_usd": pct} if net and status != "open" else {})}}


def block(first_n, first_day, wins, *, per_day=3, win=30.0, loss=-30.0):
    """30 moves, ``per_day`` a day on consecutive days, 10 tickers; ``wins`` of them win."""
    out = []
    for i in range(30):
        day = first_day + timedelta(days=i // per_day)
        out.append(trade(first_n + i, day, win if i < wins else loss, hour=14 + (i % per_day)))
    return out


def counted(trades):
    return P.counted_moves(P.moves_of(trades, 25.0))


def last_day(trades):
    return max(P.trade_day(t) for t in trades)


# ------------------------------------------------------------------ the counting --

def test_a_move_is_counted_once_with_its_first_closed_trade_after_fees():
    day = D0
    t = [trade(1, day, 20.0, ticker="TSLA", minute=11),
         trade(2, day, -50.0, ticker="TSLA", minute=27, ledger="listen_trial_weak_reason"),  # same move
         trade(3, day, -10.0, ticker="TSLA", minute=58),                 # 31 min after the last: a new move
         trade(4, day, 5.0, ticker="TSLA", minute=59, direction="down"),  # the other way: its own move
         trade(5, day, 0.0, ticker="NVDA", hour=16, status="open"),      # still open
         trade(6, day, 0.0, ticker="AMD", hour=17, net=False),           # closed, no saved result
         trade(7, day, 99.0, ticker="TSLA", minute=12, ledger="listen_trial_window")]   # not the rule's
    moves = P.moves_of(t, 25.0)
    assert [(m.ticker, m.direction, len(m.trades), m.state) for m in moves] == [
        ("TSLA", "up", 2, "counted"), ("TSLA", "up", 1, "counted"), ("TSLA", "down", 1, "counted"),
        ("NVDA", "up", 1, "open"), ("AMD", "up", 1, "unsaved")]
    assert [round(m.pct, 1) for m in P.counted_moves(moves)] == [20.0, -10.0, 5.0]   # never −50, never 99
    # the window runs from the move's LATEST trade
    chain = [trade(1, day, 1.0, ticker="X", minute=0), trade(2, day, 2.0, ticker="X", minute=20),
             trade(3, day, 3.0, ticker="X", minute=40)]
    assert len(P.moves_of(chain, 25.0)) == 1 and len(P.moves_of(chain, 15.0)) == 3
    # after fees, from the saved net result only
    cheap = {"entry_premium": 0.2, "contracts": 1, "realised_pct": 0.05, "status": "closed",
             "detail": '{"net_usd": -0.3}'}
    assert round(P.net_pct(cheap), 1) == -1.5
    for bad in ({**cheap, "detail": {}}, {**cheap, "detail": None}, {**cheap, "contracts": 0},
                {**cheap, "detail": {"net_usd": True}}, {**cheap, "entry_premium": None}):
        assert P.net_pct(bad) is None


def test_a_complete_block_passes_on_the_average_and_the_winners():
    v = P.judge(counted(block(0, D0, 16)))
    assert v.passed and v.n == 30 and round(v.avg_pct, 1) == 2.0 and v.days == 10 and v.tickers == 10
    assert not P.judge(counted(block(0, D0, 15))).passed                 # average exactly 0
    v = P.judge(counted(block(0, D0, 14, win=60.0)))                     # big wins, under half
    assert not v.passed and v.reason == "fewer than half were profitable"
    v = P.judge(counted(block(0, D0, 20))[:29])                          # never a run that is not complete
    assert not v.passed and v.reason.startswith("not complete: 29 moves, 10 trading days, 10 tickers")


def busy(first_n, first_day, days, per_day, pct=lambda i: 30.0, tickers=10):
    return [trade(first_n + i, first_day + timedelta(days=i // per_day), pct(i),
                  ticker=TICKERS[i % tickers], hour=14, minute=(i % per_day) * 2)
            for i in range(days * per_day)]


def test_a_block_goes_on_filling_until_it_has_the_days_and_the_tickers_too():
    """Review (MEDIUM): with a fixed 30, a rule that books more than three moves a day
    failed every block for "too few days" however good it was — and each such failure
    asked for one more block, for good. Too concentrated is "not complete yet"."""
    five = counted(busy(0, D0, 9, 5))                                    # 45 moves, nine days
    assert P.complete_len(five) is None and P.spread(five) == (45, 9, 10)
    five = counted(busy(0, D0, 12, 5))                                   # the tenth day's first move
    assert P.complete_len(five) == 46
    assert P.complete_len(counted(block(0, D0, 20))) == 30               # three a day: exactly 30
    seven = counted(busy(0, D0, 12, 3, tickers=7))
    assert P.complete_len(seven) is None                                 # never eight tickers
    assert P.complete_len(counted(busy(0, D0, 12, 3, tickers=7)
                                  + [trade(500, D0 + timedelta(days=12), 5.0, ticker="NEW")])) == 37
    # a good busy rule is promoted: two blocks of 46 and 45, not a single failure
    trades = busy(0, D0, 30, 5, pct=lambda i: 30.0 if i % 5 else -30.0)  # four of five win
    st, rows = run_days(trades)
    assert [(r["event"], r["n"], r["days"], r["required"]) for r in rows[:2]] == [
        ("passed", 46, 10, 2), ("promoted", 45, 10, 2)]
    assert all(r["event"] != "failed" for r in rows) and st.state == "live"
    assert rows[0]["day"] == (D0 + timedelta(days=9)).isoformat()        # the day it became complete
    # a bad busy rule fails on its results, with more than 30 moves in the block
    st, rows = run_days(busy(0, D0, 12, 5, pct=lambda i: -30.0))
    assert (rows[0]["event"], rows[0]["n"], rows[0]["reason"]) == (
        "failed", 46, "the average result is not above zero; fewer than half were profitable")


# ------------------------------------------------------------------ the verdicts --

def run_days(trades, st=P.State(), **kw):
    return P.replay(counted(trades), last_day(trades), st, at=datetime(2027, 3, 1, tzinfo=timezone.utc), **kw)


def test_two_blocks_in_a_row_promote_and_a_failed_block_asks_for_one_more_up_to_four():
    good = block(0, D0, 20) + block(30, D0 + timedelta(days=10), 20)
    st, rows = run_days(good)
    assert [(r["block_no"], r["event"], r["streak"], r["required"], r["state"]) for r in rows] == [
        (1, "passed", 1, 2, "test"), (2, "promoted", 2, 2, "live")]
    assert st.state == "live" and st.promoted_day == D0 + timedelta(days=19)
    assert rows[1]["promoted_day"] == "2027-01-23" and rows[0]["promoted_day"] is None
    assert rows[0]["avg_pct"] == 10.0 and rows[0]["win_share"] == 0.6667 and rows[0]["n"] == 30
    # pass, FAIL, pass, pass: not promoted — three in a row are needed now
    mixed = (block(0, D0, 20) + block(30, D0 + timedelta(days=10), 10)
             + block(60, D0 + timedelta(days=20), 20) + block(90, D0 + timedelta(days=30), 20))
    st, rows = run_days(mixed)
    assert [(r["event"], r["streak"], r["required"]) for r in rows] == [
        ("passed", 1, 2), ("failed", 0, 3), ("passed", 1, 3), ("passed", 2, 3)]
    assert st.state == "test"
    st, more = run_days(mixed + block(120, D0 + timedelta(days=40), 20), )
    assert more[-1]["event"] == "promoted" and more[-1]["required"] == 3
    # the number stops at four and never comes down
    bad = []
    for i in range(5):
        bad += block(30 * i, D0 + timedelta(days=10 * i), 5)
    st, rows = run_days(bad)
    assert [r["required"] for r in rows] == [3, 4, 4, 4, 4] and st.required == 4
    st2, rows2 = run_days(bad + block(150, D0 + timedelta(days=50), 25))
    assert rows2[-1]["event"] == "passed" and rows2[-1]["required"] == 4 and st2.state == "test"


def test_a_promoted_rule_is_pulled_back_early_as_one_event_and_starts_a_new_block():
    """Reviewer's nit: the pull-back also ends the block being filled — that is ONE
    event: required goes 2 → 3, not 4; one row, keyed by the block number."""
    good = block(0, D0, 20) + block(30, D0 + timedelta(days=10), 20)
    after = D0 + timedelta(days=20)
    losers = [trade(100 + i, after + timedelta(days=i // 3), -30.0, hour=14 + i % 3) for i in range(12)]
    st, rows = run_days(good + losers)
    assert [r["event"] for r in rows] == ["passed", "promoted", "pulled_back"]
    pb = rows[-1]
    # judged at the day's end: the day the 10th closed, with all 12 that had closed by then
    assert (pb["block_no"], pb["cut"], pb["passed"], pb["n"], pb["required"], pb["streak"], pb["state"]) == (
        3, True, False, 12, 3, 0, "test")
    assert pb["day"] == (after + timedelta(days=3)).isoformat()
    assert "the 12 moves since promotion average -30.0%" in pb["reason"] and pb["promoted_day"] is None
    assert st.state == "test" and st.required == 3 and st.block_no == 3
    # block numbers only go up: the next counted move starts block 4, and it is test-only
    later = [trade(150 + i, after + timedelta(days=4), 30.0, hour=14, minute=i) for i in range(2)]
    st2, rows2 = run_days(good + losers + later)
    assert [r["event"] for r in rows2] == ["passed", "promoted", "pulled_back"]
    assert len([m for m in counted(good + losers + later) if m.key > st2.last_key]) == 2
    # nine losers are not enough; a mild average is not a stop
    assert [r["event"] for r in run_days(good + losers[:9])[1]] == ["passed", "promoted"]
    mild = [trade(200 + i, after + timedelta(days=i // 3), 30.0 if i % 2 else -45.0, hour=14 + i % 3)
            for i in range(12)]
    assert [r["event"] for r in run_days(good + mild)[1]] == ["passed", "promoted"]   # −7.5 %
    assert [r["event"] for r in run_days(good + mild, stop_avg_pct=-5.0)[1]][-1] == "pulled_back"
    # moves OPENED on the promotion day or before never count as "since promotion"
    same_day = [trade(300 + i, D0 + timedelta(days=19), -30.0, hour=16, minute=i) for i in range(12)]
    assert [r["event"] for r in run_days(good + same_day)[1]] == ["passed", "promoted"]


def test_a_missed_evening_is_a_late_verdict_not_a_different_one():
    trades = (block(0, D0, 20) + block(30, D0 + timedelta(days=10), 20)
              + [trade(100 + i, D0 + timedelta(days=20 + i // 3), -30.0, hour=14 + i % 3) for i in range(12)])
    whole = [{k: v for k, v in r.items() if k != "day"} | {"day": r["day"]} for r in run_days(trades)[1]]
    st, rows = P.State(), []
    for d in sorted({P.trade_day(t) for t in trades}):                    # every evening, one by one
        st, new = P.replay(counted([t for t in trades if P.trade_day(t) <= d]), d, st,
                           at=datetime(2027, 3, 1, tzinfo=timezone.utc))
        rows += new
    assert rows == whole
    # and from the recorded rows alone the state is the same
    assert P.state_of(rows) == st


# ----------------------------------------------------------------------- the part --

class DB:
    def __init__(self, trades=()):
        self.trades = list(trades)
        self.rows: list[dict] = []
        self.fail: set[str] = set()
        self.updates: list = []

    async def select_many(self, table, select="*", filters=None, order=None, limit=None, offset=0):
        if table in self.fail:
            return None
        src = self.rows if table == P.TABLE else self.trades
        if table == P.TRADES:
            assert filters == {"account_key": "in.(listen_test,listen_trial_weak_reason)"}
        return [dict(r) for r in src][offset:offset + (limit or 1000)]

    async def insert_row(self, table, row):
        assert table == P.TABLE
        if "insert" in self.fail or any(r["block_no"] == row["block_no"] for r in self.rows):
            return False                                    # unique on (rule, block number)
        self.rows.append(dict(row))
        return True

    async def update_rows(self, table, filters, values):
        self.updates.append((filters, values))
        if "update" in self.fail:
            return False
        for r in self.rows:
            if f"eq.{r['block_no']}" == filters["block_no"]:
                r.update(values)
        return True


class Env:
    def __init__(self, trades=(), settings=None, mail_ok=True):
        self.db = DB(trades)
        self.sent: list[tuple[str, str]] = []
        self.mail_ok = mail_ok
        self.now = datetime(2027, 3, 1, 15, 0, tzinfo=timezone.utc)
        self.mono = 0.0
        self.settings = settings or SimpleNamespace(same_move_min=25.0, promotion=PromotionSettings())

        async def notify(subject, body):
            if not self.mail_ok:
                return False
            self.sent.append((subject, body))
            return True
        self.w = P.PromotionWatch(client=self.db, settings=lambda: self.settings, notify=notify,
                                  clock=lambda: self.now, monotonic=lambda: self.mono)


TWO = block(0, D0, 20) + block(30, D0 + timedelta(days=10), 20)


async def test_a_run_records_each_verdict_once_and_mails_it_once():
    e = Env(TWO)
    assert await e.w.run() == 2
    assert [r["event"] for r in e.db.rows] == ["passed", "promoted"]
    assert [s for s, _ in e.sent] == ["Simmer news: the confirmed-move rule block 1 passed",
                                      "Simmer news: the confirmed-move rule has passed its bar"]
    # one passing block away from booking: the email names what must be done first …
    assert "TO DO BEFORE THE NEXT BLOCK CAN PASS" in e.sent[0][1]
    assert "the Matrix one included" in e.sent[0][1] and "older than 2026-12-29" in e.sent[0][1]
    body = e.sent[1][1]
    assert "TO DO BEFORE" not in body                       # … and only then
    assert "Average result after the spread and fees: +10.0% of the premium paid" in body
    assert "Profitable: 67%" in body and "From 10 trading day(s) and 10 ticker(s)" in body
    assert "it holds more than 30 when moves come fast" in body
    assert "each new confirmed move is also booked as a paper trade for every user" in body
    assert "paper only, never sent to a broker" in body and "promotion.hold" in body
    assert "not built" not in body
    assert all(r["mailed_at"] for r in e.db.rows)
    # again, and after a restart: nothing new, no second mail
    assert await e.w.run() == 0
    again = P.PromotionWatch(client=e.db, settings=lambda: e.settings,
                             notify=e.w._notify, clock=lambda: e.now)
    assert await again.run() == 0 and len(e.db.rows) == 2 and len(e.sent) == 2
    st = again.status()
    assert (st["state"], st["effective"], st["signals"], st["streak"], st["required"]) == (
        "live", "live", "paper", 2, 2)
    assert P.PromotionWatch(client=e.db, settings=lambda: e.settings, notify=e.w._notify,
                            clock=lambda: e.now).status()["signals"] == "off"   # nothing read yet
    assert st["block_no"] == 3 and st["block_fill"] == 0 and st["since"] == {"n": 0, "avg_pct": None}
    assert (st["block_days"], st["block_tickers"], st["min_days"], st["min_tickers"], st["unsaved"]) == (0, 0, 10, 8, 0)
    assert [x["event"] for x in st["last"]] == ["promoted", "passed"] and st["faults"] == []


async def test_a_read_that_fails_records_nothing_and_shows_as_a_fault():
    for table in (P.TABLE, P.TRADES):
        e = Env(TWO)
        e.db.fail.add(table)
        assert await e.w.tick() is None and e.db.rows == [] and e.sent == []
        st = e.w.status()
        assert st["effective"] == "test" and st["faults"] == [
            "the promotion record or the test trades could not be read"]
    # a verdict another run already recorded (or a write that failed) stops this run
    e = Env(TWO)
    e.db.fail.add("insert")
    assert await e.w.run() == 0 and e.db.rows == [] and e.sent == []
    assert "block 1 was not recorded" in e.w.last_error
    e.db.fail.clear()
    assert await e.w.run() == 2                                           # the next run does it
    # more stored rows than the guard is a fault — never a count of the oldest rows only
    big = Env(TWO)
    big.db.trades = [dict(TWO[0], trade_id=f"x{i}") for i in range(2001)]
    old, P.MAX_ROWS = P.MAX_ROWS, 2000
    try:
        assert await big.w.run() is None and big.db.rows == []
    finally:
        P.MAX_ROWS = old
    assert "could not be read" in big.w.status()["faults"][0]
    # a mail that fails is tried again, shows as a fault meanwhile, and is never sent twice
    m = Env(TWO, mail_ok=False)
    assert await m.w.run() == 2 and m.sent == [] and not any(r["mailed_at"] for r in m.db.rows)
    assert m.w.status()["faults"] == ["the verdict email for block 1 could not be sent"]
    assert m.w.status()["effective"] == "test"
    m.mail_ok = True
    assert await m.w.run() == 0 and len(m.sent) == 2 and m.w.status()["faults"] == []
    none = P.PromotionWatch(client=DB(TWO), settings=lambda: m.settings, clock=lambda: m.now)
    assert await none.run() == 2
    assert none.status()["faults"] == ["the verdict email for block 1 could not be sent (no mailer)"]
    assert await m.w.run() == 0 and len(m.sent) == 2
    # sent, but the "sent" mark could not be saved: not sent again by this process
    u = Env(TWO)
    u.db.fail.add("update")
    assert await u.w.run() == 2 and len(u.sent) == 2
    assert await u.w.run() == 0 and len(u.sent) == 2 and "sent mark was not saved" in u.w.last_error
    # the order moves are consumed in does not depend on how a time is printed
    a = {"trade_id": "a", "closed_at": "2027-01-04T20:55:03+00:00"}
    b = {"trade_id": "b", "closed_at": "2027-01-04T20:55:03.5+00:00"}
    c = {"trade_id": "c", "closed_at": "2027-01-04T15:55:04-05:00"}
    keys = [P.Move("X", "up", [], t).key for t in (a, b, c)]
    assert keys == sorted(keys) and keys[0] == "2027-01-04T20:55:03.000000|a"


async def test_a_day_with_a_test_trade_still_open_is_not_judged_yet():
    late = D0 + timedelta(days=19)
    e = Env(TWO + [trade(900, late, 0.0, ticker="ZZZ", status="open")])
    assert await e.w.run() == 1                                           # block 1 only: closed days before
    assert [r["event"] for r in e.db.rows] == ["passed"]
    assert e.w.status()["faults"] == [f"a test trade of {late.isoformat()} is still open: that day is not judged yet"]   # noqa: E501
    e.db.trades[-1].update(status="closed", closed_at="2027-01-23T20:56:00+00:00", detail={"direction": "up", "net_usd": 5.0})
    assert await e.w.run() == 1 and e.db.rows[-1]["event"] == "promoted" and e.w.status()["faults"] == []


async def test_it_counts_again_only_every_half_hour_and_only_settled_days():
    e = Env(TWO)
    assert await e.w.tick() == 2
    e.mono += 60
    assert await e.w.tick() is None
    e.mono += P.RUN_EVERY_S
    assert await e.w.tick() == 0
    # … and at once when a day settles, whatever the half hour says
    e.mono += 60
    assert await e.w.tick() is None
    e.now = datetime(2027, 3, 1, 21, 10, tzinfo=timezone.utc)             # ten minutes after the close
    assert await e.w.tick() == 0
    assert await e.w.tick() is None
    # today is judged only ten minutes after its close (16:00 New York = 21:00 UTC)
    w = P.PromotionWatch(client=DB(), settings=lambda: e.settings)
    assert w.judged_day(datetime(2027, 1, 5, 21, 5, tzinfo=timezone.utc)) == date(2027, 1, 4)
    assert w.judged_day(datetime(2027, 1, 5, 21, 10, tzinfo=timezone.utc)) == date(2027, 1, 5)
    half = SimpleNamespace(session_of=lambda d: (True, datetime(d.year, d.month, d.day, 18, 0, tzinfo=timezone.utc)))
    w2 = P.PromotionWatch(client=DB(), settings=lambda: e.settings, hours=half)
    assert w2.judged_day(datetime(2027, 1, 5, 18, 10, tzinfo=timezone.utc)) == date(2027, 1, 5)
    # trades of a day not settled yet are not judged: 29 closed before, the 30th today
    e2 = Env(block(0, D0, 20))
    e2.now = datetime(2027, 1, 13, 20, 0, tzinfo=timezone.utc)            # the last day, before its close
    assert await e2.w.run() == 0 and e2.w.status()["block_fill"] == 30
    e2.now = datetime(2027, 1, 13, 21, 15, tzinfo=timezone.utc)
    assert await e2.w.run() == 1


async def test_what_keeps_a_rule_from_acting_on_its_verdict_is_shown_as_a_fault():
    e = Env(TWO)
    await e.w.tick()
    assert e.w.status()["effective"] == "live"
    off = "the test ledger is switched off: its moves are not counted"
    st = e.w.status(series=[off])
    assert st["faults"] == [off] and st["state"] == "live" and st["effective"] == "test"
    for p in (PromotionSettings(hold=True), PromotionSettings(auto=False)):
        e.settings = SimpleNamespace(same_move_min=25.0, promotion=p)
        st = e.w.status()
        assert st["state"] == "live" and st["effective"] == "test" and st["faults"] == []   # the owner's hand
    e.settings = SimpleNamespace(same_move_min=25.0, promotion=PromotionSettings())
    # a count that stopped running is a fault (the engine ticks it all the time)
    e.mono += 2 * P.RUN_EVERY_S + 61
    assert e.w.status()["faults"] == ["the count has not run for 61 minutes"]
    assert await e.w.tick() == 0 and e.w.status()["faults"] == []
    # a verdict that could not be recorded: the day is not counted
    f = Env(TWO)
    f.db.fail.add("insert")
    await f.w.tick()
    assert f.w.status()["faults"] == ["not counted since the start"] and f.w.status()["effective"] == "test"
    f.db.fail.clear()
    f.mono += P.RUN_EVERY_S
    assert await f.w.tick() == 2 and f.w.status()["faults"] == []
    # not started yet is not a fault
    fresh = Env()
    assert fresh.w.status()["faults"] == [] and fresh.w.status()["started"] is False
    assert fresh.w.status()["state"] == "test" and fresh.w.status()["required"] == 2


def test_settings_section_a_value_that_cannot_be_read_is_hold():
    assert DEFAULTS.promotion == PromotionSettings() and DEFAULTS.promotion.stop_avg_pct == -10.0
    s, w = parse({"enabled": True, "promotion": {"hold": True, "stop_avg_pct": -15, "stop_min_moves": 12}})
    assert s.promotion == PromotionSettings(hold=True, stop_min_moves=12, stop_avg_pct=-15.0) and w == []
    for bad in ({"auto": "yes"}, {"stop_avg_pct": 5}, 3):
        s, w = parse({"enabled": True, "promotion": bad})
        assert s.promotion.hold is True and any("promotion" in x for x in w)


def test_this_part_can_book_nothing_and_alert_nobody():
    """It only counts, records and shows: no trader, no alert sender, no market data,
    no model — a database client and the admin's inbox."""
    src = Path(P.__file__).read_text(encoding="utf-8")
    imports = re.findall(r"^\s*(?:from|import)\s+([\w.]+)", src, re.M)
    assert all(not m.startswith("app") for m in imports), imports
    for word in ("open_trade", "close_trade", "on_would_trade", "trial_alerts", "simmer_live",
                 "simmer_paper", "grounded_json", "tradier", ".book("):
        assert word not in src, word
    # and the service gives it nothing but the database, the settings, the inbox and the calendar
    svc = (Path(P.__file__).parent / "service.py").read_text(encoding="utf-8")
    build = svc[svc.index("promotion = _try("):svc.index("parts = Parts(router=router")]
    assert "trader" not in build and "alert" not in build and "llm" not in build


LOSERS = [trade(100 + i, D0 + timedelta(days=20 + i // 3), -15.0, hour=14 + i % 3) for i in range(12)]


async def test_settings_that_cannot_be_read_never_judge_on_a_default():
    """Review (LOW 1): the owner's stop was −25; with the section unreadable the default
    −10 pulled the rule back and raised the required number for good."""
    how = {"v": "ok"}

    def env(trades, stop=-25.0):
        e = Env(trades, settings=SimpleNamespace(
            same_move_min=25.0, promotion=PromotionSettings(stop_avg_pct=stop)))
        e.w._settings_state = lambda: how["v"]
        return e
    e = env(TWO + LOSERS)
    assert await e.w.run() == 2 and [r["event"] for r in e.db.rows] == ["passed", "promoted"]   # −15 is above −25
    # the same data with the section unreadable (the parser then hands the DEFAULT −10): no early stop
    how["v"] = "promotion"
    u = env(TWO + LOSERS, stop=-10.0)
    assert await u.w.run() == 2 and [r["event"] for r in u.db.rows] == ["passed", "promoted"]
    st = u.w.status(warnings=["promotion.stop_avg_pct: not a number ('x')", "trial.zzz: unknown key ignored"])
    assert st["effective"] == "test" and st["faults"] == [
        "the promotion settings could not be read — held, and no early stop is judged: "
        "promotion.stop_avg_pct: not a number ('x')"]
    # readable again, and the level really is −10: the stop is judged then, a late verdict
    how["v"] = "ok"
    assert await u.w.run() == 1 and u.db.rows[-1]["event"] == "pulled_back" and u.w.status()["faults"] == []
    # the settings not read at all: nothing is judged (the window that makes a move is a setting)
    how["v"] = "error"
    x = env(TWO)
    assert await x.w.run() is None and x.db.rows == [] and x.sent == []
    assert x.w.status()["faults"] == ["the listeners' settings could not be read: nothing is judged"]
    how["v"] = "ok"
    assert await x.w.run() == 2 and x.w.status()["faults"] == []


async def test_a_closed_trade_with_no_saved_result_is_counted_on_the_page():
    e = Env(TWO + [trade(900, D0, 0.0, ticker="ZZZ", net=False)])
    await e.w.run()
    assert e.w.status()["unsaved"] == 1


async def test_nothing_is_judged_while_a_test_trade_could_not_be_saved():
    """Review (LOW): the block was recorded without that move, and the trade — saved
    later with its real, earlier closing time — was behind the last consumed move and
    never counted."""
    n = {"v": 1}
    e = Env(TWO)
    e.w._unsaved_trades = lambda: n["v"]
    assert await e.w.run() == 0 and e.db.rows == [] and e.sent == []
    st = e.w.status()
    assert st["faults"] == ["a test trade could not be saved yet: nothing is judged until it is saved"]
    assert st["effective"] == "test" and st["block_fill"] == 60
    assert st["counted_through"] is None                 # nothing was judged: no day is "counted"
    # saved WHILE the trades were being read: unsaved before the read, gone after it, and
    # not in the rows that were read — the look before the read still holds the run
    seen = iter([1, 0])
    r = Env(TWO)
    r.w._unsaved_trades = lambda: next(seen, 0)
    assert await r.w.run() == 0 and r.db.rows == []
    assert await r.w.run() == 2                          # the next run reads it with the rest
    # saved (it closed in the middle of block 1): it is in the count, and the verdicts come late
    n["v"] = 0
    e.db.trades.append(trade(900, D0 + timedelta(days=4), -30.0, ticker="ZZZ"))
    assert await e.w.run() == 2 and e.w.status()["faults"] == []
    assert [(r["event"], r["n"]) for r in e.db.rows] == [("passed", 30), ("promoted", 30)]
    used = [m for m in counted(e.db.trades) if m.key <= e.db.rows[0]["last_key"]]
    assert "ZZZ" in {m.ticker for m in used}
