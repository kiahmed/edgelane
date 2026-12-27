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
