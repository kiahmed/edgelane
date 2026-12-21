"""Lab runner (spec §7.4, §13 P0): knowable-only explain replay, look-ahead guards,
variants vs baselines, and the markdown report. No network, no golden file needed."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.path_a.contracts import (Breakout, EventType, GoldenCase, NewsItem, Source,
                                  TapeFeatures)
from app.path_a.lab import run
from app.path_a.prompts import ET

T0 = datetime(2026, 12, 15, 10, 15, tzinfo=ET)


@pytest.fixture(autouse=True)
def _fwd_from_case(monkeypatch):
    """No bar files here: the forward return is the case's stored fwd_ret_pct."""
    from app.path_a.lab import scorecard
    monkeypatch.setattr(scorecard, "golden_forward_return",
                        lambda c, t, m: (c.fwd_ret_pct or {}).get(f"{m}m"))


def item(t, headline="Company beats estimates and raises guidance", d="up",
         verified=True, url="https://wire.test/a", et=EventType.EARNINGS, rel=1.0,
         origin="golden"):
    return NewsItem("XYZ", et, headline, t, d, rel, 1.0, 0.9,
                    [Source(url, "Wire", t, headline, verified)], origin=origin)


def case(i, knowable, direction="up", regime="up", fwd15=2.5):
    return GoldenCase(case_id=f"XYZ-{i}", ticker="XYZ", move_start=T0 + timedelta(days=i),
                      session="regular", direction=direction, move_pct=4.0,
                      knowable=knowable, fwd_ret_pct={"15m": fwd15, "30m": fwd15},
                      peak_min=12, giveback_pct=20.0, character="impulse",
                      event_type=knowable[0].event_type if knowable else EventType.NONE,
                      regime=regime, source="manual")


def bo(ts, direction="up"):
    f = TapeFeatures(ts=ts, ret_pct=3.0 if direction == "up" else -3.0, move_z=5, rel_volume=4,
                     rel_volume_premove=5, buy_sell_imbalance=0.0, cum_delta=0,
                     large_print_share=0, vwap_distance_pct=1.0)
    return Breakout("XYZ", ts, ts - timedelta(minutes=3), direction, f)


def test_best_knowable_respects_window_and_now():
    now = T0
    early = item(T0 - timedelta(hours=3), "old")
    fresh = item(T0 - timedelta(minutes=10), "fresh")
    future = item(T0 + timedelta(minutes=1), "future")
    assert run.best_knowable([early, fresh, future], T0 - timedelta(hours=1), now) is fresh
    assert run.best_knowable([early, future], T0 - timedelta(hours=1), now) is None


async def test_explain_case_verified_from_feed():
    c = case(0, [item(T0 - timedelta(minutes=15))])
    e = await run.explain_case(c)
    assert e.error is None and not e.nothing_found
    assert e.event_type is EventType.EARNINGS and e.direction == "up"
    assert e.sources[0].verified and e.backend == "fake" and e.cost_usd == 0


async def test_explain_case_unverified_source_stays_unverified():
    # an LLM-written item (Path B's catalyst note): origin "search", never code-dated
    c = case(0, [item(T0 - timedelta(minutes=15), verified=False, origin="search")])
    e = await run.explain_case(c)
    assert not e.nothing_found and not e.sources[0].verified


async def test_explain_case_no_news_is_nothing_new():
    e = await run.explain_case(case(0, []))
    assert e.nothing_found and e.event_type is EventType.NONE and e.error is None


async def test_explain_case_uses_detection_time_not_future():
    news = item(T0 + timedelta(minutes=2))            # published after move start …
    c = case(0, [news])
    assert (await run.explain_case(c)).nothing_found  # … not knowable at move_start
    e = await run.explain_case(c, bo(T0 + timedelta(minutes=5)))
    assert not e.nothing_found                         # knowable by detection time


def test_first_fire_any_direction_inside_window():
    c = case(0, [])
    fires = [bo(T0 - timedelta(minutes=30)),            # long before → ignored
             bo(T0 + timedelta(minutes=2), "down"),     # first near the move (wrong way)
             bo(T0 + timedelta(minutes=4), "up"),
             bo(T0 + timedelta(minutes=50))]            # after the impulse
    assert run.first_fire(c, fires).direction == "down"
    assert run.first_fire(c, fires[:1]) is None


def _no_split(monkeypatch):
    monkeypatch.setattr(run, "split_cases", lambda cases: ([], list(cases), "test: unsplit"))


def test_run_lab_writes_report(tmp_path, monkeypatch):
    _no_split(monkeypatch)
    cs = [case(i, [item(T0 + timedelta(days=i) - timedelta(minutes=20))]) for i in range(6)]
    cs += [case(10 + i, [], direction="down", regime="up", fwd15=-2.0) for i in range(3)]
    res = run.run_lab(cs, out_dir=tmp_path, today=date(2026, 12, 20), use_tape=False)
    assert res.path == tmp_path / "report_20261220.md" and res.path.exists()
    names = list(res.details)
    assert "baseline_coin" in names and "baseline_regime" in names
    assert any(n.startswith("decide-v1+explain_v1") for n in names)
    assert any("/no-tape" in n for n in names) and any("/no-explain" in n for n in names)
    for n, ds in res.decisions.items():
        assert len(ds) == len(cs), n
    txt = res.path.read_text()
    assert "# Path A lab report — 2026-12-20" in txt
    assert "| `baseline_regime` |" in txt and "## Tape replay" in txt
    assert "no-headline cases (event type none or empty `knowable`): 3" in txt
    assert not res.errors
    s = res.details["baseline_regime"].score
    assert abs(s.direction_hit_rate - 6 / 9) < 1e-3


def test_run_lab_without_write(tmp_path, monkeypatch):
    _no_split(monkeypatch)
    res = run.run_lab([case(0, [])], write=False, use_tape=False)
    assert res.path is None and "## Scorecard" in res.report


def test_run_lab_headline_is_held_out_and_negatives_count(monkeypatch):
    from dataclasses import replace
    pos = [case(i, [item(T0 + timedelta(days=i) - timedelta(minutes=20))]) for i in range(6)]
    neg = [replace(case(20 + i, [], direction="none", fwd15=0.1), case_id=f"XYZ-{20 + i}-N",
                   source="negative") for i in range(4)]
    cs = pos + neg
    cut = T0 + timedelta(days=3)
    monkeypatch.setattr(run, "split_cases", lambda cases: (
        [c for c in cases if c.move_start < cut], [c for c in cases if c.move_start >= cut],
        "test split"))
    res = run.run_lab(cs, write=False, use_tape=False, today=date(2026, 12, 20))
    held = res.details["baseline_coin"]
    assert res.n_held_out == 7 and res.n_in_sample == 3
    assert held.score.n == 7 and held.pos_n == 3 and held.neg_n == 4
    assert res.details_in_sample["baseline_coin"].score.n == 3
    assert "## Scorecard — held-out dates (headline)" in res.report
    assert "## In-sample dates — LOO, not time-ordered — NOT a result" in res.report
    assert "**4 negatives**" in res.report


def test_profiles_for_held_out_never_see_held_out(monkeypatch):
    seen = []
    import app.path_a.taxonomy as tx
    monkeypatch.setattr(tx, "learn_profiles", lambda train: seen.append({c.case_id for c in train}) or {})
    cs = [case(i, []) for i in range(4)]
    run.loo_profiles(cs, frozenset({"XYZ-2", "XYZ-3"}))
    assert seen[0] == {"XYZ-1"} and seen[1] == {"XYZ-0"}          # LOO in-sample
    assert seen[2] == {"XYZ-0", "XYZ-1"} and len(seen) == 3        # held-out: in-sample only


def test_lab_decide_calls_use_zero_clock_skew(monkeypatch):
    import app.path_a.decide as dm
    got = []
    real = dm.decide_case

    def spy(*a, **kw):
        got.append(kw.get("settings"))
        return real(*a, **kw)
    monkeypatch.setattr(dm, "decide_case", spy)
    _no_split(monkeypatch)
    run.run_lab([case(0, [item(T0 - timedelta(minutes=5))])], write=False, use_tape=False)
    assert got and all(s == {"clock_skew_min": 0} for s in got)


def test_report_has_limits_box_and_abstain_as_miss(monkeypatch):
    _no_split(monkeypatch)
    res = run.run_lab([case(0, [])], write=False, use_tape=False)
    assert res.report.index("**Limits") < res.report.index("## Golden set")
    assert "acc. (abstain = miss)" in res.report



def test_verdict_lines_follow_the_numbers():
    from types import SimpleNamespace
    bad = SimpleNamespace(tape_summary=SimpleNamespace(by_interval={"5min": {
        "neg_fires": 3, "n_neg": 12, "neg_fire_rate": 0.25, "median_move_left": 0.35}}))
    v = run.detector_verdict(bad)
    assert v.startswith("The detector is not validated against its objective")
    assert "3/12 fizzled moves (25.0 %) against the ≤ 10% target" in v
    assert "35.0 % of the move left, held-out 5min" in v
    assert v.endswith("Forward shadow data is required before the detector gates anything.")
    none = SimpleNamespace(tape_summary=None)
    assert "no clean out-of-sample row" in run.detector_verdict(none)


def test_conclusion_at_top_of_report(monkeypatch):
    _no_split(monkeypatch)
    res = run.run_lab([case(0, [])], write=False, use_tape=False)
    r = res.report
    assert r.index("## Conclusion") < r.index("## Golden set")
    assert "not proven better than tape momentum at +15 min (W/L 0/0" in r
    assert "not proven better than follow-the-regime; too few go calls (0) to judge" in r


def test_report_headline_is_forward_return_and_label_hit_is_circular(monkeypatch):
    _no_split(monkeypatch)
    # labelled up and the news says up, but the price fell after the decision
    cs = [case(i, [item(T0 + timedelta(days=i) - timedelta(minutes=20))], fwd15=-1.0)
          for i in range(6)]
    res = run.run_lab(cs, write=False, use_tape=False, today=date(2026, 12, 20))
    reg = res.details["baseline_regime"]
    assert reg.label_hit_rate == 1.0 and reg.score.direction_hit_rate == 0.0
    txt = res.report
    assert "**hit +15m fwd** (scorable)" in txt and "hit vs labelled move (circular)" in txt
    assert "forward return" in txt.split("## Conclusion")[0]          # in the Limits box
    assert "n/a (n too small)" in txt                                  # calibration, n < 10
    assert "`feed_match`" in txt


def test_explicit_fwd_fn_is_used(monkeypatch):
    _no_split(monkeypatch)
    cs = [case(i, [item(T0 + timedelta(days=i) - timedelta(minutes=20))]) for i in range(4)]
    seen = []

    def fwd(c, t, m):
        seen.append((c.case_id, t, m))
        return -0.5
    res = run.run_lab(cs, write=False, use_tape=False, today=date(2026, 12, 20), fwd=fwd)
    assert seen and {m for _, _, m in seen} == {15, 30}
    assert res.details["baseline_regime"].score.direction_hit_rate == 0.0


def test_tape_momentum_baseline_uses_decide_timestamps_and_is_the_bar(monkeypatch):
    from app.path_a.contracts import Bar
    from app.path_a.lab.baselines import MOMENTUM_VERSION
    _no_split(monkeypatch)
    cs = [case(i, [item(T0 + timedelta(days=i) - timedelta(minutes=20))]) for i in range(4)]
    # rising bars around every case → momentum says up wherever decide looks
    bars = {c.case_id: [Bar(c.move_start + timedelta(minutes=m), 1, 1, 1, 100.0 + m, 10)
                        for m in range(-60, 60)] for c in cs}
    res = run.run_lab(cs, write=False, use_tape=False, today=date(2026, 12, 20), bars=bars)
    full = next(n for n in res.details if n.startswith("decide-v1+"))
    mom = res.decisions[MOMENTUM_VERSION]
    assert [m.ts for m in mom] == [d.ts for d in res.decisions[full]]
    assert all(m.direction == "up" for m in mom)
    d = res.details[full]
    # decide and momentum agree on every case → no discordant cases → can't beat it
    assert d.momentum_wins == d.momentum_losses == 0 and not d.beats_momentum
    assert "**vs tape momentum W/L (p)**" in res.report
    assert "p vs 50 % (continuation-selected set)" in res.report
    assert "tape momentum" in res.report.split("## Golden set")[0]          # in Conclusion
