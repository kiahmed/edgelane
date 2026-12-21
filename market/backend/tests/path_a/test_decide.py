"""Deterministic decision rules (spec §5A 3–4, §8.1, §8.2, C5/C6)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.path_a.contracts import (
    Breakout, EventType, Explanation, GoldenCase, NewsItem, Source, TapeFeatures,
)
from app.path_a.decide import (
    DEFAULT_SETTINGS, RULE_VERSION, decide, decide_case, fresh_window_start, read_tape,
    source_is_fresh,
)
from app.path_a.taxonomy import ReactionProfile, default_profile

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 15, 10, 50, tzinfo=ET)        # Tuesday, after the overnight window


def feats(ret=4.0, z=4.0, rvp=4.0, vwap=1.5, imb=0.0, delta=0.0, large=0.0,
          sector=None, rel=3.5, sess=None) -> TapeFeatures:
    return TapeFeatures(ts=NOW, ret_pct=ret, move_z=z, rel_volume=rel,
                        rel_volume_premove=rvp, buy_sell_imbalance=imb, cum_delta=delta,
                        large_print_share=large, vwap_distance_pct=vwap,
                        sector_ret_pct=sector, session_ret_pct=sess)


def brk(direction="up", minutes=6, **kw) -> Breakout:
    sign = 1 if direction == "up" else -1
    kw.setdefault("ret", 4.0 * sign)
    kw.setdefault("z", 4.0 * sign)
    kw.setdefault("vwap", 1.5 * sign)
    return Breakout(ticker="NVDA", ts=NOW, move_start=NOW - timedelta(minutes=minutes),
                    direction=direction, features=feats(**kw))


def src(minutes_ago=10, verified=True) -> Source:
    return Source(url="https://example.com/a", publisher="Example Wire",
                  published_at=NOW - timedelta(minutes=minutes_ago), quote="…",
                  verified=verified)


def news(direction="up", minutes_ago=10, et=EventType.EARNINGS, cred=0.9,
         origin="search", verified=True, headline="Nvidia beats Q3 estimates") -> NewsItem:
    return NewsItem(ticker="NVDA", event_type=et, headline=headline,
                    published_at=NOW - timedelta(minutes=minutes_ago), direction=direction,
                    relevance=1.0, novelty=1.0, credibility=cred,
                    sources=[src(minutes_ago, verified)], origin=origin)


def expl(direction="up", et=EventType.EARNINGS, cred=0.9, verified=True, minutes_ago=10,
         **kw) -> Explanation:
    return Explanation(ticker="NVDA", asked_at=NOW, event_type=et, cause="Q3 beat",
                       direction=direction, novelty=1.0, credibility=cred,
                       sources=[src(minutes_ago, verified)], prompt_version="explain-v1",
                       backend="fake", latency_s=1.0, **kw)


def run(b=None, e=None, n=(), regime=None, profile=None, now=NOW, settings=None):
    return decide(b, e, list(n), regime, profile, now, settings)


# ------------------------------------------------------------------- go ----

def test_news_backed_fresh_credible_with_tape_is_go():
    d = run(brk("up"), expl("up"), [news("up")], regime="up")
    assert d.state == "go" and d.direction == "up"
    assert d.conviction >= DEFAULT_SETTINGS["go_threshold"]
    assert d.rule_version == RULE_VERSION and d.ticker == "NVDA"
    assert any("verified fresh" in r for r in d.reasons)


def test_down_move_mirrors_up():
    d = run(brk("down"), expl("down"), [news("down")], regime="down")
    assert d.state == "go" and d.direction == "down"


def test_go_needs_the_tape():
    d = run(None, expl("up"), [news("up")], regime="up")
    assert d.state != "go" and d.direction == "up"


def test_tape_against_the_news_is_not_go():
    d = run(brk("down"), expl("up"), [news("up")], regime=None)
    assert d.state != "go"
    assert any("against the call" in r for r in d.reasons)


def test_weak_tape_lowers_conviction():
    strong = run(brk("up"), expl("up"), regime="up")
    weak = run(brk("up", z=1.2, rvp=1.2, vwap=0.1), expl("up"), regime="up")
    assert weak.conviction < strong.conviction
    assert weak.state != "go"


# ------------------------------------------------------------------ C6 ----

def test_no_verified_fresh_source_caps_at_50():
    d = run(brk("up"), expl("up", verified=False), [news("up", verified=False)], regime="up")
    assert d.conviction <= 50 and d.state in ("watch", "quiet")
    assert any("story only" in r for r in d.reasons)


def test_verified_but_outside_the_window_is_not_fresh():
    d = run(brk("up"), expl("up", minutes_ago=180), regime="up")
    assert d.conviction <= 50 and d.state != "go"


def test_code_dated_feed_item_counts_as_verified():
    # feed timestamps are set by code (provider API), not by the LLM
    d = run(brk("up"), None, [news("up", origin="feed", verified=False)], regime="up")
    assert d.state == "go"
    d2 = run(brk("up"), None, [news("up", origin="search", verified=False)], regime="up")
    assert d2.conviction <= 50


def test_overnight_window_backs_the_next_morning():
    morning = datetime(2026, 12, 14, 7, 42, tzinfo=ET)            # Monday pre-market
    start = fresh_window_start(morning)
    assert start == datetime(2026, 12, 11, 16, 0, tzinfo=ET)      # Friday's close
    after_close = datetime(2026, 12, 11, 16, 5, tzinfo=ET)
    assert source_is_fresh(after_close, morning)
    assert not source_is_fresh(after_close, NOW)                  # 10:50 → 60-min window
    assert not source_is_fresh(None, morning)
    assert not source_is_fresh(morning + timedelta(minutes=30), morning)   # future


# ------------------------------------------------------------- no news ----

def test_no_findable_news_is_no_chase():
    d = run(brk("up"), expl("up", nothing_found=True), [], regime="up")
    assert d.state in ("watch", "quiet") and d.conviction <= 50
    assert any("no chase" in r for r in d.reasons)
    assert any("nothing new" in r for r in d.reasons)


def test_research_error_is_explain_missing_not_no_news():
    e = expl("up", error="timeout")
    d = run(brk("up"), e, [news("up", origin="feed")], regime="up")
    assert d.state == "go"                                  # news + tape still decide
    assert any("explain missing (timeout)" in r for r in d.reasons)
    assert not any("no findable news" in r for r in d.reasons)
    d2 = run(brk("up"), e, [], regime="up")
    assert d2.state != "go"
    assert any("research unavailable" in r for r in d2.reasons)


def test_repeat_story_cannot_trigger():
    first = news("up", minutes_ago=50, headline="Nvidia beats Q3 earnings estimates")
    first = replace(first, published_at=NOW - timedelta(hours=30),
                    sources=[src(60 * 30)])
    again = news("up", minutes_ago=5, headline="Nvidia beats Q3 earnings estimates again")
    d = run(brk("up"), None, [first, again], regime="up")
    assert d.state != "go"
    assert any("no chase" in r for r in d.reasons)


def test_look_ahead_news_is_ignored():
    future = replace(news("up"), published_at=NOW + timedelta(minutes=30),
                     sources=[Source("u", "p", NOW + timedelta(minutes=30), "q", True)])
    d = run(brk("up"), None, [future], regime="up")
    assert d.state != "go" and any("no chase" in r for r in d.reasons)


def test_low_relevance_and_credibility_dropped():
    junk = replace(news("up"), relevance=0.1)
    rumor = replace(news("up"), credibility=0.1)
    d = run(brk("up"), None, [junk, rumor], regime="up")
    assert d.state != "go"
    assert any("2 news item(s) dropped" in r for r in d.reasons)


def test_other_tickers_news_ignored():
    amd = replace(news("up"), ticker="AMD")
    d = run(brk("up"), None, [amd], regime="up")
    assert d.state != "go"


def test_nothing_at_all_is_quiet_none():
    d = run(None, None, [], regime=None)
    assert (d.state, d.direction, d.conviction, d.character) == ("quiet", "none", 0, "unclear")


# -------------------------------------------------------------- regime ----

def test_regime_alone_sets_direction_but_never_go():
    d = run(None, None, [], regime="down")
    assert d.direction == "down" and d.state == "quiet" and d.conviction < 50


def test_against_regime_without_verified_catalyst_capped():
    d = run(brk("up"), expl("up", verified=False), regime="down")
    assert d.state != "go" and d.conviction <= 50
    # macro news isn't stock-specific → no override
    d2 = run(brk("up"), expl("up", et=EventType.MACRO), regime="down")
    assert d2.state != "go" and d2.conviction <= 50
    assert any("without a verified stock-specific catalyst" in r for r in d2.reasons)


def test_against_regime_on_verified_stock_specific_catalyst_can_go():
    d = run(brk("up"), expl("up"), [news("up")], regime="down")
    assert d.direction == "up" and d.state == "go"
    assert any("on a verified stock-specific catalyst" in r for r in d.reasons)
    aligned = run(brk("up"), expl("up"), [news("up")], regime="up")
    assert aligned.conviction > d.conviction                # regime still weighs


def test_low_credibility_catalyst_cannot_beat_regime():
    d = run(brk("up"), expl("up", cred=0.6), regime="down")
    assert d.state != "go"


def test_sector_led_move_is_not_a_stock_specific_catalyst():
    b = brk("up", sector=3.5)
    d = run(b, expl("up"), [news("up")], regime="down")
    assert d.state != "go"
    assert any("sector-led" in r for r in d.reasons)


def test_unverified_news_against_regime_without_tape_follows_regime():
    d = run(None, expl("up", verified=False, cred=0.5), regime="down")
    assert d.direction == "down"


# ---------------------------------------------------------------- tape ----

def test_bar_only_imbalance_is_unknown_not_against():
    t = read_tape(brk("up", imb=0.0, delta=0.0, large=0.0))
    assert "imbalance" not in t.parts
    t2 = read_tape(brk("up", imb=-0.5, delta=-1000.0))
    assert t2.parts["imbalance"] == 0.0 and t2.strength < t.strength
    t3 = read_tape(brk("up", imb=0.4, delta=5000.0, large=0.2))
    assert t3.parts["imbalance"] == 1.0


def test_tape_strength_bounds_and_fallback_volume():
    t = read_tape(brk("up", z=10, rvp=10))
    assert t.strength == 1.0
    t0 = read_tape(brk("up", rvp=0.0, rel=3.0))       # pre-move pace missing → rel_volume
    assert t0.parts["vol"] == 1.0
    assert read_tape(None) is None


# ----------------------------------------------------------- character ----

def test_default_projection_is_impulse_with_profile_size():
    d = run(brk("up"), expl("up", et=EventType.ANALYST), regime="up")
    p = default_profile(EventType.ANALYST)
    assert d.character == "impulse"
    assert d.expected_move_pct == max(p.typical_move_pct, 4.0)
    assert d.horizon_min == max(DEFAULT_SETTINGS["min_horizon_min"], p.impulse_min - 6)


def test_held_move_projects_trend_day_to_the_close():
    b = brk("up", minutes=45, vwap=2.5)
    d = run(b, expl("up"), [news("up")], regime="up")
    assert d.character == "trend_day"
    assert d.horizon_min == int((datetime(2026, 12, 15, 16, 0, tzinfo=ET) - NOW)
                                .total_seconds() // 60)
    assert d.expected_move_pct == pytest.approx(
        max(default_profile(EventType.EARNINGS).typical_move_pct, 4.0) * 1.5)


def test_profile_map_uses_the_lead_event_type():
    big = ReactionProfile(EventType.MNA, 15.0, 0.6, 15, 20.0, 0.1, n=20, source="learned")
    d = run(brk("up"), expl("up", et=EventType.MNA), regime="up",
            profile={EventType.MNA: big})
    assert d.expected_move_pct == 15.0
    assert any("mna profile, n=20" in r for r in d.reasons)


def test_settings_override_threshold():
    d = run(brk("up"), expl("up"), regime="up", settings={"go_threshold": 99})
    assert d.state == "watch"


def test_conviction_is_bounded_int():
    d = run(brk("up", z=50, rvp=50), expl("up", cred=1.0), [news("up", cred=1.0)], regime="up")
    assert isinstance(d.conviction, int) and 0 <= d.conviction <= 100


# ---------------------------------------------------------- decide_case ----

def test_decide_case_uses_knowable_and_regime():
    item = replace(news("up", origin="golden", verified=False),
                   published_at=NOW - timedelta(minutes=8), sources=[])
    case = GoldenCase(case_id="g1", ticker="NVDA", move_start=NOW, session="regular",
                      direction="up", move_pct=5.0, knowable=[item],
                      fwd_ret_pct={"15m": 2.0}, peak_min=12, giveback_pct=30.0,
                      character="impulse", event_type=EventType.EARNINGS, regime="up")
    d = decide_case(case, breakout=brk("up"))
    assert d.state == "go" and d.ticker == "NVDA" and d.ts == NOW
    d0 = decide_case(case)                    # no replayed tape → can't be go
    assert d0.state != "go" and d0.ts == case.move_start


def test_explanation_and_same_news_story_count_once():
    from app.path_a.decide import explanation_evidence, merge_explanation, news_evidence
    up = news("up", headline="Nvidia Q3 beat")
    e = expl("up")                                       # cause "Q3 beat"
    ev = [news_evidence(up, NOW)]
    merged = merge_explanation(ev, explanation_evidence(e, NOW), "Nvidia Q3 beat", [up])
    assert len(merged) == 1 and merged[0].verified_fresh
    other = merge_explanation(ev, explanation_evidence(e, NOW), "Pentagon contract win", [up])
    assert len(other) == 2
    # a duplicated story can't outvote a different, opposite story
    down = news("down", headline="Nvidia hit by China export ban", minutes_ago=5)
    d1 = run(brk("up"), None, [up, down], regime=None)
    e2 = replace(e, cause="Nvidia Q3 beat")
    d2 = run(brk("up"), e2, [up, down], regime=None)
    assert d1.conviction == d2.conviction


def test_paraphrased_cause_with_same_url_counts_once():
    from app.path_a.decide import (explanation_evidence, merge_explanation, news_evidence,
                                   normalise_url)
    item = replace(news("up", headline="Nvidia tops third-quarter forecasts"),
                   sources=[Source("https://www.Example.com/story/123?utm=x#top", "Example",
                                   NOW - timedelta(minutes=10), "q", True)])
    e = expl("up")
    e.sources = [Source("HTTPS://WWW.EXAMPLE.COM/story/123/", "Example",
                        NOW - timedelta(minutes=10), "q", True)]
    cause = "chipmaker posts record data-centre sales"     # paraphrase: no word overlap
    ev = [news_evidence(item, NOW)]
    ex_ev = explanation_evidence(e, NOW)
    assert len(merge_explanation(ev, ex_ev, cause, [item], None, e.sources)) == 1
    assert len(merge_explanation(ev, ex_ev, cause, [item])) == 2          # no URLs → no match
    other = [Source("https://www.example.com/story/999", "Example", None, "q", True)]
    assert len(merge_explanation(ev, ex_ev, cause, [item], None, other)) == 2
    down = replace(ex_ev, sign=-1)                                         # direction rule holds
    assert len(merge_explanation(ev, down, cause, [item], None, e.sources)) == 2
    assert normalise_url("https://Host.com/a/?q=1#f") == "https://host.com/a"
    assert normalise_url("not a url") == ""


def test_gap_day_move_is_not_vetoed_by_small_move_z():
    """Detector day_move route (§5A step 1): a pre-market gap has no pre-move
    window, so move_z / pre-move volume are ~0 — size vs the prior close confirms."""
    b = brk("up", z=0.3, rvp=0.0, rel=0.0, vwap=0.1, ret=0.4)
    weak = read_tape(b)
    assert weak.strength < DEFAULT_SETTINGS["min_tape_strength"]
    assert "vol" not in weak.parts                        # unknown volume left out
    b = brk("up", z=0.3, rvp=0.0, rel=0.0, vwap=0.1, ret=0.4, sess=6.0)   # +6 % vs prior close
    t = read_tape(b)
    assert t.strength >= 0.7 and t.parts["route"] == 1.0
    d = run(b, expl("up"), [news("up")], regime="up")
    assert d.state == "go"
    assert d.expected_move_pct >= 6.0
    against = brk("up", z=0.3, rvp=0.0, rel=0.0, vwap=0.1, ret=0.4, sess=-6.0)
    assert read_tape(against).strength == weak.strength   # gap the other way → no help


def test_sector_led_uses_the_session_move_for_gaps():
    b = brk("up", ret=0.5, sector=2.0, sess=8.0)
    assert not read_tape(b).sector_led                    # 2 % sector vs 8 % gap


def test_premarket_gap_day_move_breakout_end_to_end():
    """A day_move fire in pre-market: +5 % vs the prior close on the session's first
    prints, move_z ≈ 0, no pre-move window, VWAP ≈ price — backed by after-close
    earnings (overnight freshness) → go, impulse, size ≥ the gap."""
    t = datetime(2026, 12, 15, 7, 42, tzinfo=ET)
    f = TapeFeatures(ts=t, ret_pct=0.2, move_z=0.1, rel_volume=0.0, rel_volume_premove=0.0,
                     buy_sell_imbalance=0.0, cum_delta=0.0, large_print_share=0.0,
                     vwap_distance_pct=0.05, session_ret_pct=5.0)
    b = Breakout("NVDA", t, t - timedelta(minutes=2), "up", f, session="premarket")
    pub = datetime(2026, 12, 14, 16, 10, tzinfo=ET)       # after Monday's close
    item = NewsItem("NVDA", EventType.EARNINGS, "Nvidia beats Q3 estimates", pub, "up",
                    1.0, 1.0, 0.9, [Source("https://example.com/q3", "Wire", pub, "q", True)],
                    origin="feed")
    d = decide(b, None, [item], "up", None, t)
    assert d.state == "go" and d.direction == "up" and d.conviction >= 70
    assert d.expected_move_pct >= 5.0
    no_gap = replace(b, features=replace(f, session_ret_pct=None))
    assert decide(no_gap, None, [item], "up", None, t).state != "go"


def test_decide_case_never_reads_the_labelled_event_type():
    """case.event_type is labelled from post-move headlines (look-ahead): the
    decision and the profile must come from the knowable items only."""
    item = replace(news("up", origin="golden", verified=False, et=EventType.ANALYST),
                   published_at=NOW - timedelta(minutes=8), sources=[])
    big = {EventType.MNA: ReactionProfile(EventType.MNA, 20.0, 0.6, 15, 20.0, 0.1, n=30,
                                          source="learned")}

    def mk(label, knowable):
        return GoldenCase(case_id="g2", ticker="NVDA", move_start=NOW, session="regular",
                          direction="up", move_pct=5.0, knowable=knowable, fwd_ret_pct={},
                          peak_min=None, giveback_pct=None, character="impulse",
                          event_type=label, regime="up")
    a = decide_case(mk(EventType.MNA, [item]), breakout=brk("up"), profiles=big)
    b = decide_case(mk(EventType.EARNINGS, [item]), breakout=brk("up"), profiles=big)
    assert (a.state, a.conviction, a.expected_move_pct, a.reasons) == (
        b.state, b.conviction, b.expected_move_pct, b.reasons)
    assert any("analyst profile" in r for r in a.reasons)
    assert a.expected_move_pct < 20.0                      # MNA profile never used
    empty = decide_case(mk(EventType.MNA, []), breakout=brk("up"), profiles=big)
    assert any("none profile" in r for r in empty.reasons)


def test_lab_helper_has_no_clock_skew():
    just_after = replace(news("up", origin="golden", verified=False),
                         published_at=NOW + timedelta(minutes=1), sources=[])
    live = run(brk("up"), None, [just_after], regime="up")            # skew 2 → accepted
    assert live.state == "go"
    case = GoldenCase(case_id="g3", ticker="NVDA", move_start=NOW, session="regular",
                      direction="up", move_pct=5.0, knowable=[just_after], fwd_ret_pct={},
                      peak_min=None, giveback_pct=None, character="impulse",
                      event_type=EventType.EARNINGS, regime="up")
    lab = decide_case(case, breakout=brk("up"))
    assert lab.state != "go" and any("no chase" in r for r in lab.reasons)
