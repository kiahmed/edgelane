"""Reaction profiles + novelty rule (spec §5C rows 1–3)."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.path_a.contracts import EventType, GoldenCase, NewsItem
from app.path_a.taxonomy import (
    DEFAULT_PROFILES, LEARN_DEFAULTS, NOVELTY_DEFAULTS, can_trigger, default_profile,
    held_share, is_repeat, is_stock_specific, learn_profile, learn_profiles, rescore_novelty,
    similarity,
)

ET = ZoneInfo("America/New_York")
T0 = datetime(2026, 12, 15, 9, 45, tzinfo=ET)


def case(i: int, et=EventType.EARNINGS, move=6.0, fwd60=4.0, peak=20, give=30.0,
         character="impulse", ticker="NVDA", direction="up") -> GoldenCase:
    return GoldenCase(
        case_id=f"c{i}", ticker=ticker, move_start=T0, session="regular",
        direction=direction, move_pct=move, knowable=[],
        fwd_ret_pct={"15m": 3.0, "30m": 3.5, "60m": fwd60, "close": 2.0},
        peak_min=peak, giveback_pct=give, character=character, event_type=et)


def item(headline, minutes_ago=5, novelty=1.0, ticker="NVDA") -> NewsItem:
    return NewsItem(ticker=ticker, event_type=EventType.EARNINGS, headline=headline,
                    published_at=T0 - timedelta(minutes=minutes_ago), direction="up",
                    relevance=1.0, novelty=novelty, credibility=0.9)


def test_every_event_type_has_a_conservative_default():
    assert set(DEFAULT_PROFILES) == set(EventType)
    for p in DEFAULT_PROFILES.values():
        assert 0 < p.typical_move_pct <= 6.0          # leans small on purpose
        assert 0 <= p.continuation_rate <= 0.6
        assert 0 <= p.trend_day_rate <= 0.4
        assert 5 <= p.impulse_min <= 60
        assert p.source == "default" and p.n == 0


def test_stock_specific_types():
    assert is_stock_specific(EventType.EARNINGS)
    assert is_stock_specific(EventType.KEY_PERSON)
    assert not is_stock_specific(EventType.MACRO)
    assert not is_stock_specific(EventType.NONE)
    assert not is_stock_specific(EventType.OTHER)


def test_below_min_samples_falls_back_to_default():
    cases = [case(i) for i in range(LEARN_DEFAULTS["min_samples"] - 1)]
    p = learn_profile(EventType.EARNINGS, cases)
    d = default_profile(EventType.EARNINGS)
    assert p.source == "default" and p.n == len(cases)
    assert (p.typical_move_pct, p.continuation_rate) == (d.typical_move_pct, d.continuation_rate)


def test_learns_with_shrinkage_toward_the_prior():
    # 12 cases: move 10 %, all held (60m ≥ ½ move), all trend days, peak 40 min
    cases = [case(i, move=10.0, fwd60=6.0, peak=40, give=10.0, character="trend_day")
             for i in range(12)]
    p = learn_profile(EventType.EARNINGS, cases)
    d = default_profile(EventType.EARNINGS)
    k = LEARN_DEFAULTS["prior_weight"]
    assert p.source == "learned" and p.n == 12
    assert p.typical_move_pct == round((12 * 10.0 + k * d.typical_move_pct) / (12 + k), 3)
    assert d.continuation_rate < p.continuation_rate < 1.0
    assert d.trend_day_rate < p.trend_day_rate < 1.0
    assert d.impulse_min < p.impulse_min < 40


def test_continuation_rule_and_missing_fields():
    held = [case(i, move=6.0, fwd60=3.0) for i in range(5)]          # 3 ≥ ½·6 → held
    faded = [case(10 + i, move=6.0, fwd60=1.0) for i in range(5)]    # gave back
    down = [case(20, move=-6.0, fwd60=-4.0, direction="down")]       # held, down
    nofwd = case(30)
    nofwd.fwd_ret_pct = {}
    nopeak = case(31, peak=None, give=None)
    p = learn_profile(EventType.EARNINGS, held + faded + down + [nofwd, nopeak],
                      {"prior_weight": 0})
    assert p.continuation_rate == round(7 / 12, 3)      # nofwd skipped for this field only
    assert p.n == 13


def test_gap_case_uses_anchor_not_start():
    # gapped +8 % overnight (anchor 100 → start 108), peak 110 (+10 % from anchor);
    # +60m it is back at 104: fwd from start = −3.7 %, held = 4/10 = 0.4 < ½
    c = case(1, move=10.0, fwd60=(104 / 108 - 1) * 100)
    c.notes = "prev_close=100; anchor=100; start=108"
    assert held_share(c, "60m") == pytest.approx(0.4, abs=1e-3)
    c2 = case(2, move=10.0, fwd60=(107 / 108 - 1) * 100)
    c2.notes = "prev_close=100; anchor=100; start=108"
    assert held_share(c2, "60m") == pytest.approx(0.7, abs=1e-3)   # naive compare would say < 0
    assert held_share(case(3, move=6.0, fwd60=3.0), "60m") == pytest.approx(0.5)


def test_learn_profiles_per_type_and_ticker():
    cases = [case(i) for i in range(8)] + [case(100 + i, et=EventType.ANALYST,
                                                ticker="AAPL") for i in range(3)]
    profs = learn_profiles(cases)
    assert set(profs) == set(EventType)
    assert profs[EventType.EARNINGS].source == "learned"
    assert profs[EventType.ANALYST].source == "default"   # 3 < min_samples
    assert profs[EventType.MNA].source == "default"
    only_aapl = learn_profiles(cases, ticker="aapl")
    assert only_aapl[EventType.EARNINGS].source == "default"


def test_similarity_and_repeat():
    a = "Nvidia beats Q3 earnings, raises guidance"
    b = "NVIDIA beats Q3 earnings and raises guidance"
    assert similarity(a, b) >= NOVELTY_DEFAULTS["repeat_similarity"]
    assert similarity(a, "Fed holds rates steady") < 0.2
    first, again = item(a, minutes_ago=30), item(b, minutes_ago=5)
    assert is_repeat(again, [first])
    assert not is_repeat(first, [again])           # the first report is not a repeat
    assert not is_repeat(again, [item(a, minutes_ago=30, ticker="AMD")])


def test_rescore_novelty_lowers_repeats_and_stale_only():
    first = item("Nvidia beats Q3 earnings, raises guidance", minutes_ago=30)
    again = item("NVIDIA beats Q3 earnings and raises guidance", minutes_ago=5)
    other = item("Nvidia wins Pentagon AI contract", minutes_ago=3)
    old = item("Nvidia announces stock split", minutes_ago=60 * 30)
    out = rescore_novelty([first, again, other, old], now=T0)
    assert out[0].novelty == 1.0
    assert out[1].novelty == NOVELTY_DEFAULTS["repeat_novelty"]
    assert out[2].novelty == 1.0
    assert out[3].novelty == NOVELTY_DEFAULTS["repeat_novelty"]   # > 24 h old
    assert again.novelty == 1.0                                    # input not mutated
    assert not can_trigger(out[1]) and can_trigger(out[0])


def test_history_repeat_and_never_raises_novelty():
    told = item("Tesla recalls 2 million vehicles over autopilot", minutes_ago=600)
    now_item = item("Tesla recalls 2 million vehicles over Autopilot", minutes_ago=2,
                    novelty=0.3)
    out = rescore_novelty([now_item], now=T0, history=[told])
    assert out[0].novelty == min(0.3, NOVELTY_DEFAULTS["repeat_novelty"])
    low = item("brand new story", novelty=0.1)
    assert rescore_novelty([low], now=T0)[0].novelty == 0.1


def test_none_event_type_cannot_trigger():
    it = item("x")
    it.event_type = EventType.NONE
    assert not can_trigger(it)


def test_undated_items_are_not_repeats_but_kept():
    undated = NewsItem("NVDA", EventType.EARNINGS, "Nvidia beats Q3 earnings", None,
                       "up", 1.0, 0.9, 0.8)
    out = rescore_novelty([undated, item("Nvidia beats Q3 earnings")], now=T0)
    assert out[0].novelty == 0.9
