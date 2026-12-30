"""tools/path_a_relate.py — the read-only replay of headlines against volume surges
(spec §18.29 step 1). The parts that decide what the report can claim: a check never
sees a bar that had not finished, a price after the day's close is no result, the first
pass is the first one, and posts of one story count once."""
from __future__ import annotations

import importlib.util
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.path_a.listen.settings import ListenSettings

ET = ZoneInfo("America/New_York")
DAY = date(2026, 12, 23)

_spec = importlib.util.spec_from_file_location(
    "path_a_relate", Path(__file__).resolve().parents[3] / "tools" / "path_a_relate.py")
relate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(relate)


def at(h: int, m: int, s: int = 0) -> datetime:
    return datetime.combine(DAY, time(h, m, s), tzinfo=ET)


def rows(start: datetime, n: int, price: float = 100.0, volume: int = 1000,
         bumps: dict | None = None) -> list:
    """n quiet 1-min bars from ``start``; ``bumps`` = {minute index: (close, volume)}."""
    out, px = [], price
    for i in range(n):
        t = start + timedelta(minutes=i)
        c, v = (bumps or {}).get(i, (px, volume))
        out.append([t.hour * 60 + t.minute, px, max(px, c), min(px, c), c, v])
        px = c
    return out


def test_a_check_sees_finished_bars_only():
    d = relate.Day("TSLA", DAY, rows(at(10, 0), 10), [])
    assert [b.ts for b in d.upto(at(10, 3))][-1] == at(10, 2)     # 10:02 ended at 10:03
    assert [b.ts for b in d.upto(at(10, 3, 59))][-1] == at(10, 2)  # 10:03 still forming
    assert d.upto(at(10, 0)) == []


def test_a_price_after_the_close_or_a_stale_one_is_no_result():
    d = relate.Day("TSLA", DAY, rows(at(12, 30), 60), [], close=at(13, 0))
    assert d.close_at(at(12, 45)) == 100.0
    assert d.close_at(at(13, 0)) == 100.0
    assert d.close_at(at(13, 15)) is None                         # after a half day's close
    gap = relate.Day("TSLA", DAY, rows(at(10, 0), 5), [])
    assert gap.close_at(at(10, 30)) is None                       # last trade 25 min old
    assert d.after(at(12, 50), "up") == {15: None, 30: None}
    assert not d.regular(at(13, 0)) and d.regular(at(12, 59)) and not d.regular(at(9, 34))


def test_the_first_pass_is_the_first_minute_the_live_test_passes():
    s = ListenSettings()
    # 40 quiet bars, the headline at 10:40:20, the surge bar is 10:43 (index 43)
    bars = rows(at(10, 0), 80, bumps={43: (100.0 * (1 + 2 * s.move_min_pct / 100), 50_000)})
    d = relate.Day("TSLA", DAY, bars, [])
    since = at(10, 40, 20)
    assert d.first_pass(since, "up", 5, s) == 4                    # seen once 10:43 finished
    assert d.first_pass(since, "up", 30, s) == 4
    assert d.first_pass(since, "up", 3, s) is None                 # too short a window
    assert d.first_pass(since, "down", 30, s) is None
    # a move that passes and fades is still a pass at its first minute
    faded = rows(at(10, 0), 80, bumps={43: (100.0 * (1 + 2 * s.move_min_pct / 100), 50_000),
                                       45: (100.0, 1000)})
    assert relate.Day("TSLA", DAY, faded, []).first_pass(since, "up", 30, s) == 4


def test_surges_come_from_the_bars_with_the_ears_own_rule():
    s = ListenSettings()
    bars = rows(at(10, 0), 60, bumps={30: (100.0 * (1 - 2 * s.move_min_pct / 100), 50_000)})
    got = relate.Day("TSLA", DAY, bars, []).surges(s)
    assert [(g["end"], g["dir"]) for g in got][:1] == [(at(10, 31), "down")]


def test_posts_of_one_story_count_once():
    def item(minute: int, direction: str, ticker: str = "TSLA") -> dict:
        t = at(11, 0) + timedelta(minutes=minute)
        return {"ticker": ticker, "heard_at": t.isoformat(), "published_at": t.isoformat(),
                "verdict": {"relevant": True, "direction": direction}}
    got = relate.one_per_story([item(0, "up"), item(10, "up"), item(35, "up"),   # a chain
                                item(5, "down"), item(120, "up"), item(3, "up", "NVDA")])
    assert [(r["ticker"], relate.hm(relate.since_of(r)), r["verdict"]["direction"]) for r in got] == [
        ("TSLA", "11:00", "up"), ("NVDA", "11:03", "up"), ("TSLA", "11:05", "down"),
        ("TSLA", "13:00", "up")]


def test_an_option_reading_that_is_missing_is_not_neutral():
    snap = {"t": "10:20:00", "s": 100.0, "e": "2026-12-24",
            "c": [[100, 1.0, 1.2, 10]], "p": [[100, 1.0, 1.2, 10]]}
    d = relate.Day("TSLA", DAY, rows(at(10, 0), 60), [snap])
    assert d.options(at(10, 30), at(10, 45), "up") == ("no reading", None)   # nothing after
    later = dict(snap, t="10:47:00")
    d2 = relate.Day("TSLA", DAY, rows(at(10, 0), 60), [snap, later])
    assert d2.options(at(10, 30), at(10, 45), "up") == ("neutral", 2.0)      # read 2 min late
    assert d2.options(at(10, 10), at(10, 45), "up") == ("no reading", None)  # none before it
    assert d2.snap_at(at(10, 47, 1)) is d2.snaps[1] and d2.snap_at(at(10, 50)) is None
    # the puts gain 50% on 20× the calls' volume: that contradicts an up move, confirms a down
    puts_up = dict(snap, t="10:47:00", p=[[100, 1.5, 1.8, 410]], c=[[100, 1.0, 1.2, 30]])
    d3 = relate.Day("TSLA", DAY, rows(at(10, 0), 60), [snap, puts_up])
    assert d3.options(at(10, 30), at(10, 45), "up")[0] == "contradict"
    assert d3.options(at(10, 30), at(10, 45), "down")[0] == "confirm"


def test_lives_own_saved_options_answer_is_read_off_the_item():
    step = lambda **kw: {"steps": [{"name": "stock", "ok": True}, dict(name="options", **kw)]}  # noqa: E731
    read = {"base_at": "2026-12-23T15:00:00+00:00", "now_at": "2026-12-23T15:05:00+00:00"}
    assert relate.saved_options(step(ok=True, data=read)) == "confirm"
    assert relate.saved_options(step(ok=None, data=read)) == "neutral"
    assert relate.saved_options(step(ok=None, data={**read, "contradict": {"side": "puts"}})) == "contradict"
    assert relate.saved_options(step(ok=None, reason="not read yet", data={})) is None
    assert relate.saved_options({"steps": []}) is None


def test_a_window_the_close_cuts_short_is_not_counted():
    d = relate.Day("SPY", DAY, rows(at(15, 0), 60), [])            # closes 16:00
    assert d.has_window(at(15, 30, 40), 30) and not d.has_window(at(15, 31), 30)
    assert not d.has_window(at(15, 58), 5) and d.has_window(at(15, 55, 59), 5)
    half = relate.Day("SPY", DAY, rows(at(12, 0), 60), [], close=at(13, 0))
    assert not half.has_window(at(12, 50), 15)


def test_the_window_runs_from_when_we_heard_not_from_the_publish_time():
    s = ListenSettings()
    # published 10:40, heard 10:50 (a late post); the surge bar is 10:43
    bars = rows(at(10, 0), 90, bumps={43: (100.0 * (1 + 2 * s.move_min_pct / 100), 50_000)})
    d = relate.Day("TSLA", DAY, bars, [])
    assert d.first_pass(at(10, 40), "up", 5, s) == 4                         # no lag
    assert d.first_pass(at(10, 40), "up", 5, s, heard=at(10, 50, 10)) == 1   # first check
    # … and a move that had faded before we heard is not credited
    faded = rows(at(10, 0), 90, bumps={43: (100.0 * (1 + 2 * s.move_min_pct / 100), 50_000),
                                       45: (100.0, 1000)})
    assert relate.Day("TSLA", DAY, faded, []).first_pass(
        at(10, 40), "up", 30, s, heard=at(10, 50, 10)) is None


def test_overlapping_control_minutes_are_few_independent_windows():
    mins = [at(11, 0) + timedelta(minutes=i) for i in range(31)]            # 11:00 … 11:30
    assert relate.independent(mins) == 2
    assert relate.independent(mins[:30]) == 1 and relate.independent([]) == 0


def test_one_post_on_several_tickers_is_one_post():
    a = {"id": 1, "item_key": "x-1", "ticker": "DE"}
    b = {"id": 2, "item_key": "x-1", "ticker": "ADM"}
    c = {"id": 3, "item_key": None, "ticker": "TSLA"}
    assert relate.post_of(a) == relate.post_of(b) != relate.post_of(c)
    assert not relate.is_news({"platform": "options"}) and relate.is_news({"platform": "x"})


# ---- section 5: the trial rules and the test trades (spec §18.31) ----------------

def move_item(ticker, heard, *, direction="up", passes=None, trial=None, verdict=None,
              test=None):
    st = [{"name": "stock", "ok": True, "reason": "", "at": heard.isoformat(),
           "data": {"passes": passes or []}}]
    if verdict is not None:
        st.append({"name": "verdict", "ok": False, "reason": "", "at": heard.isoformat(),
                   "data": verdict})
    if test is not None:
        st.append({"name": "test", "ok": test, "reason": "", "at": heard.isoformat(), "data": {}})
    if trial is not None:
        st.append({"name": "trial", "ok": None, "reason": "",
                   "at": (heard + timedelta(minutes=4)).isoformat(), "data": trial})
    return {"ticker": ticker, "platform": "tape", "heard_at": heard.isoformat(),
            "direction": direction, "steps": st}


def test_the_tier_pass_is_the_last_saved_pass_and_the_trials_own_record_wins():
    it = move_item("TSLA", at(10, 10), passes=[{"s": 30}, {"s": 90}])
    assert relate.tier_pass_at(it) == at(10, 11, 30)
    it = move_item("TSLA", at(10, 10), passes=[{"s": 30}], trial={"label": "weak_reason", "tier_pass_s": 60})
    assert relate.tier_pass_at(it) == at(10, 11)
    assert relate.tier_pass_at(move_item("TSLA", at(10, 10))) is None      # no pass saved
    assert relate.tier_pass_at(move_item("TSLA", at(10, 10), passes=[{"s": True}])) is None


def opt(it, ok=True):
    it["steps"].append({"name": "options", "ok": ok, "reason": "", "at": "", "data": {}})
    return it


def test_which_moves_count_as_confirmed_without_a_passing_reason():
    weak = move_item("TSLA", at(10, 10), trial={"label": "weak_reason", "tier": "strong"})
    assert relate.no_news_kind(weak) == "weak reason"
    so = move_item("TSLA", at(10, 10), trial={"label": "weak_reason", "tier": "stock_only"})
    assert relate.no_news_kind(so) == "weak reason, stock only"
    unrated = move_item("TSLA", at(10, 10), trial={"label": "weak_reason", "tier": "strong", "unrated": True})
    assert relate.no_news_kind(unrated) is None                    # not a reason judged weak
    # a weak_reason step that broke saved no tier: the options step says which (review)
    broke = {"label": "weak_reason", "booked": 0, "fault": "RuntimeError"}
    assert relate.no_news_kind(opt(move_item("TSLA", at(10, 10), trial=broke))) == "weak reason"
    assert relate.no_news_kind(opt(move_item("TSLA", at(10, 10), trial=broke), None)) == "weak reason, stock only"
    # "no reason" is what the SEARCH said — also with the test ledger off (no test step)
    none = opt(move_item("TSLA", at(10, 10), verdict={"fail": "none", "found_nothing": True}))
    assert relate.no_news_kind(none) == "no reason" and not relate.move_booked(none)
    booked = opt(move_item("TSLA", at(10, 10), verdict={"fail": "none", "found_nothing": True}, test=True))
    assert relate.no_news_kind(booked) == "no reason" and relate.move_booked(booked)
    assert relate.no_news_kind(move_item("TSLA", at(10, 10), verdict={"fail": "none", "found_nothing": True})) == "no reason, stock only"
    # a search that was not made, or a reason pointing another way, is neither
    assert relate.no_news_kind(opt(move_item("TSLA", at(10, 10), verdict={"fail": "not_searched", "found_nothing": False}, test=None))) is None
    assert relate.no_news_kind(opt(move_item("TSLA", at(10, 10), verdict={"fail": "direction"}, test=True))) is None
    # a weak reason stored before the rule existed: counted, and said to be unchecked
    old = opt(move_item("TSLA", at(10, 10), verdict={"fail": "weak"}))
    assert relate.no_news_kind(old) == "weak reason (no trial step; rating not saved)"
    off = move_item("TSLA", at(10, 10), verdict={"fail": "weak", "rating": {}, "unrated": False})
    assert relate.no_news_kind(off) == "weak reason, stock only (no trial step)"
    assert relate.no_news_kind(move_item("TSLA", at(10, 10), verdict={"fail": "weak", "rating": {}, "unrated": True})) is None
    news_row = {**weak, "platform": "x"}
    assert relate.no_news_kind(news_row) is None                   # a headline is not a move


def test_the_trial_section_prices_a_move_from_the_tier_pass_not_from_the_search():
    # +1 % between the tier pass (10:11) and the trial (10:14); flat afterwards
    d = relate.Day("TSLA", DAY, rows(at(9, 30), 120, bumps={42: (101.0, 5000)}), [])
    weak = move_item("TSLA", at(10, 10), passes=[{"s": 60}],
                     trial={"label": "weak_reason", "tier": "strong", "tier_pass_s": 60, "booked": 1})
    none = opt(move_item("TSLA", at(10, 10), direction="down", passes=[{"s": 60}],
                         verdict={"fail": "none", "found_nothing": True}, test=True))
    gone = opt(move_item("RKLB", at(10, 10), passes=[{"s": 60}],
                         verdict={"fail": "none", "found_nothing": True}, test=True))
    other = move_item("TSLA", at(11, 0), trial={"label": "window", "booked": 0, "fault": "RuntimeError"})
    other["platform"] = "x"
    out = relate.trial_section([weak, none, gone, other],
                               lambda r: d if r["ticker"] == "TSLA" else None)
    text = "\n".join(out)
    assert "| weak_reason | 1 | 1 | 0 | 0 | 0 |" in text and "| window | 1 | 0 | 0 | 0 | 1 |" in text
    assert "| weak reason | 1 | 1 | 0 | +1.00% | +1.00% | 1/1 (100%) | 0 |" in text
    assert "| no reason | 1 | 1 | 0 | -1.00% | -1.00% | 0/1 (0%) | 0 |" in text
    row = next(x for x in out if x.startswith(f"| {DAY} | 10:11 | TSLA | up | weak reason |"))
    assert "| yes |" in row and "180 s later" in row
    first, late = row.split("|")[8], row.split("|")[9]
    assert "+1.00" in first and "+0.00" in late                    # the search cost the move
    assert "Left out: 1 such item(s)" in text
    assert relate.trial_section([], lambda r: None)[-1] == "None stored in this range."


def test_one_move_is_counted_once_and_its_repeats_are_printed_beside_it():
    """Review 2026-12-29 (MEDIUM): the watch looks again after its 15-minute pause and
    live refuses the second trade of a move within 25 — both items carried a step, and
    the move was counted twice toward the bar."""
    d = relate.Day("TSLA", DAY, rows(at(9, 30), 200), [])
    none = lambda h, m, test: opt(move_item(                         # noqa: E731
        "TSLA", at(h, m), passes=[{"s": 60}], verdict={"fail": "none", "found_nothing": True}, test=test))
    weak = lambda h, m, tr: move_item("TSLA", at(h, m), passes=[{"s": 60}],  # noqa: E731
                                      trial={"label": "weak_reason", "tier": "strong", **tr})
    items = [none(10, 10, True), none(10, 26, None),                 # the same move, refused
             weak(11, 0, {"booked": 0}), weak(11, 16, {"booked": 1}),  # first refused, repeat booked
             none(11, 40, None),                 # 23 min after the booking at 11:17: still that move
             none(12, 30, None),                                     # a new move
             opt(move_item("TSLA", at(10, 20), direction="down", passes=[{"s": 60}],
                           verdict={"fail": "none", "found_nothing": True}))]  # the other direction
    out = relate.trial_section(list(reversed(items)), lambda r: d, 25.0)     # order must not matter
    text = "\n".join(out)
    assert "| no reason | 3 | 1 | 1 |" in text
    assert "| weak reason | 1 | 1 | 2 |" in text                     # booked by its repeat
    row = next(x for x in out if "| 11:01 | TSLA | up | weak reason |" in x)
    assert "| yes | 11:17 weak reason (booked), 11:41 no reason |" in row
    row = next(x for x in out if "| 10:11 | TSLA | up | no reason |" in x)
    assert "| yes | 10:27 no reason |" in row
    assert sum(1 for x in out if x.startswith(f"| {DAY} |")) == 4
    # a move that changes case on its second item still counts once, under its first
    out = relate.trial_section([none(10, 10, None), weak(10, 26, {"booked": 1})], lambda r: d, 25.0)
    text = "\n".join(out)
    assert "| no reason | 1 | 1 | 1 |" in text and "| weak reason | 0 | 0 | 0 |" in text


def test_the_repeat_window_runs_from_the_moves_latest_booked_item_as_lives_does():
    """Review (LOW): 10:10 refused by a limit, 10:26 books, 10:42 — live refuses it as
    the same move (16 min after the BOOKED one); it must not be a second move here."""
    d = relate.Day("TSLA", DAY, rows(at(9, 30), 200), [])
    none = lambda h, m, test: opt(move_item(                         # noqa: E731
        "TSLA", at(h, m), passes=[{"s": 60}], verdict={"fail": "none", "found_nothing": True}, test=test))
    out = relate.trial_section([none(10, 10, False), none(10, 26, True), none(10, 42, None)],
                               lambda r: d, 25.0)
    assert "| no reason | 1 | 1 | 2 |" in "\n".join(out)
    # nothing booked: the window stays at the first item — 10:42 is 31 min later, a new move
    out = relate.trial_section([none(10, 10, False), none(10, 26, False), none(10, 42, None)],
                               lambda r: d, 25.0)
    assert "| no reason | 2 | 0 | 1 |" in "\n".join(out)


def test_the_bar_counts_a_move_with_a_closed_trade_once_with_its_first_closed_trade():
    d = relate.Day("TSLA", DAY, rows(at(9, 30), 300), [])

    # the items table returns the id as a dashed uuid; a trade carries the bare hex
    # (found on production 2026-12-29: without this the bar read 0 of 30)
    uid = lambda i: f"9f53e8d5-1bd2-51a5-8063-b515da25ae{ord(i):02x}"   # noqa: E731

    def mv(i, h, m, **kw):
        it = opt(move_item("TSLA", at(h, m), passes=[{"s": 60}], **kw))
        it["id"] = uid(i)
        return it
    none = dict(verdict={"fail": "none", "found_nothing": True}, test=True)
    weak = dict(trial={"label": "weak_reason", "tier": "strong", "booked": 1})
    items = [mv("a", 10, 10, **none), mv("b", 10, 26, **weak),      # one move, booked in BOTH ledgers
             mv("c", 12, 0, **weak),                                # closed, a loss
             mv("d", 13, 0, **none),                                # still open
             mv("e", 14, 0, **none)]                                # no trade row at all
    so = move_item("TSLA", at(15, 0), passes=[{"s": 60}], verdict={"fail": "none", "found_nothing": True})
    so["id"] = uid("f")                 # a stock-only item: live never books one in these
                                        # ledgers — if a trade is there, the ledger is the rule

    def tr(item, ledger, opened, net, status="closed", entry=1.0):
        # one contract at $1.00 = $100 paid: a net of $20 is +20 %
        return {"account_key": ledger, "status": status, "opened_at": opened, "ticker": "TSLA",
                "entry_premium": entry, "contracts": 1, "realised_pct": 9.99,   # gross: never used
                "detail": {} if net is None else {"net_usd": net, "fees_usd": 1.3},
                "tca": {"item_id": uid(item).replace("-", "")}}
    trades = [tr("b", "listen_trial_weak_reason", "2026-12-23T15:27:00+00:00", -50.0),
              tr("a", "listen_test", "2026-12-23T15:11:00+00:00", 20.0),
              tr("c", "listen_trial_weak_reason", "2026-12-23T17:01:00+00:00", -10.0),
              tr("d", "listen_test", "2026-12-23T18:01:00+00:00", -0.65, "open"),
              tr("f", "listen_test", "2026-12-23T20:01:00+00:00", 90.0),
              tr("a", "listen_trial_window", "2026-12-23T15:00:00+00:00", 90.0)]   # another ledger
    text = "\n".join(relate.trial_section(items + [so], lambda r: d, 25.0, trades))
    # counted by the engine's own function, from the trades alone (§18.35): a + b are one
    # move, c one, f one; d is still open; the other ledger is not the rule's
    assert "**The bar (§18.31): 3 of 30 moves with a closed test trade**" in text
    assert "Average result +33.3% of the premium paid, after the spread and fees" in text
    assert "profitable 2/3 (67%)" in text
    assert "1 more with a trade still open" in text and "nothing is judged yet" in text
    assert "(no reason): +20.0% in listen_test" in text             # the FIRST closed, not −50 %
    assert "-50.0%" not in text and "999" not in text
    from app.path_a.listen import promotion
    mine = promotion.counted_moves(promotion.moves_of(trades, 25.0))
    assert [round(m.pct, 1) for m in mine] == [20.0, -10.0, 90.0]    # the same numbers, by construction
    # ledgers not read: said, never a zero
    text = "\n".join(relate.trial_section(items, lambda r: d, 25.0, None))
    assert "The test ledgers were not read" in text and "of 30 moves" not in text


def test_the_result_is_after_fees_and_a_trade_without_a_saved_net_is_not_counted():
    """Review (MEDIUM): realised_pct leaves the fees out — $1.30 a round trip turns a
    small winner on a cheap option into a loser."""
    t = {"entry_premium": 0.2, "contracts": 1, "realised_pct": 0.05, "status": "closed",
         "detail": {"net_usd": -0.3, "fees_usd": 1.3}}               # +$1.00 gross, −$0.30 net
    assert round(relate.net_pct(t), 1) == -1.5
    assert relate.net_pct({**t, "detail": json_str({"net_usd": 4.0})}) == 20.0   # detail as text
    for bad in ({**t, "detail": {}}, {**t, "detail": None}, {**t, "entry_premium": None},
                {**t, "contracts": 0}, {**t, "detail": {"net_usd": True}}):
        assert relate.net_pct(bad) is None
    assert relate.first_closed([{**t, "detail": {}}]) is None        # never the gross figure
    d = relate.Day("TSLA", DAY, rows(at(9, 30), 300), [])
    it = opt(move_item("TSLA", at(10, 10), passes=[{"s": 60}],
                       verdict={"fail": "none", "found_nothing": True}, test=True))
    it["id"] = "9f53e8d5-1bd2-51a5-8063-b515da25aef7"
    row = {**t, "account_key": "listen_test", "ticker": "TSLA", "opened_at": "2026-12-23T15:11:00+00:00",
           "tca": {"item_id": "9f53e8d51bd251a58063b515da25aef7"}}
    text = "\n".join(relate.trial_section([it], lambda r: d, 25.0, [{**row, "detail": {}}]))
    assert "0 of 30 moves" in text and "1 more closed with no saved net result — not counted" in text
    text = "\n".join(relate.trial_section([it], lambda r: d, 25.0, [row]))
    assert "1 of 30 moves" in text and "profitable 0/1 (0%)" in text and "-1.5%" in text


def test_a_closed_trade_that_matches_no_move_is_said():
    """Review (LOW): this is how the dashed-uuid bug looked — 0 of 30 and not a word."""
    d = relate.Day("TSLA", DAY, rows(at(9, 30), 300), [])
    row = {"account_key": "listen_test", "ticker": "RKLB", "status": "closed", "entry_premium": 1.0,
           "contracts": 1, "detail": {"net_usd": 5.0}, "opened_at": "2026-12-23T15:11:00+00:00",
           "tca": {"item_id": "nobody"}}
    it = opt(move_item("TSLA", at(10, 10), passes=[{"s": 60}],
                       verdict={"fail": "none", "found_nothing": True}))
    it["id"] = "x"
    text = "\n".join(relate.trial_section([it], lambda r: d, 25.0, [row, {**row, "status": "open"}]))
    # the trade counts (the ledger is the rule) and the broken join is said in words
    assert "1 of 30 moves" in text and "1 more with a trade still open" not in text
    assert "**1 counted trade(s) matched no item in this range**" in text
    assert "2026-12-23T15:11 RKLB" in text and "its item is not in this range" in text


async def test_a_ledger_read_that_fails_is_said_and_the_report_goes_on(monkeypatch, capsys):
    """Review (MEDIUM): read_all raises SystemExit when the read fails — the whole report
    ended there. Tested THROUGH the read."""
    async def gone(*a, **k):
        return None
    monkeypatch.setattr(relate.sb, "select_many", gone)
    assert await relate.read_ledgers(DAY) is None
    assert "test ledgers not read: SystemExit" in capsys.readouterr().err
    seen = {}

    async def ok(table, select, filters, order, limit, offset=0):
        seen.update(table=table, select=select, filters=filters, order=order)
        return []
    monkeypatch.setattr(relate.sb, "select_many", ok)
    assert await relate.read_ledgers(DAY) == []
    assert seen["order"] == "opened_at.asc,trade_id.asc"            # ends in a unique key
    assert "detail" in seen["select"] and "realised_pct" not in seen["select"]
    assert seen["filters"] == {"account_key": "in.(listen_test,listen_trial_weak_reason)",
                               "opened_at": f"gte.{DAY}"}


def json_str(x):
    import json
    return json.dumps(x)
