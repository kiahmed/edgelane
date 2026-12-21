"""Scorecard math (spec §7.4, §8.1 (c))."""
from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from app.path_a.contracts import Decision, EventType, Explanation, GoldenCase, Source
from app.path_a.lab import scorecard as sc
from app.path_a.lab.scorecard import (binom_sf, bars_forward_return, calibration_error,
                                      calibration_table, fwd_hit, is_false_alarm,
                                      regime_decisions, score, score_detail)
from app.path_a.prompts import ET

T0 = datetime(2026, 12, 18, 9, 45, tzinfo=ET)


def case_fwd(c, t, minutes):
    """Test forward-return fn: the case's stored fwd_ret_pct at that horizon."""
    return (c.fwd_ret_pct or {}).get(f"{minutes}m")


@pytest.fixture(autouse=True)
def _fwd_from_case(monkeypatch):
    monkeypatch.setattr(sc, "golden_forward_return", case_fwd)


def case(i, direction="up", regime="up", fwd15=2.0, fwd30=None):
    fwd = {"30m": fwd30} if fwd15 is None else {"15m": fwd15}
    if fwd30 is not None and fwd15 is not None:
        fwd["30m"] = fwd30
    return GoldenCase(case_id=f"c{i}", ticker="XYZ", move_start=T0 + timedelta(days=i),
                      session="regular", direction=direction, move_pct=4.0, knowable=[],
                      fwd_ret_pct=fwd, peak_min=10, giveback_pct=None, character="impulse",
                      event_type=EventType.EARNINGS, regime=regime)


def dec(c, direction="up", state="go", conviction=75, lead_s=0):
    return Decision(ticker=c.ticker, ts=c.move_start - timedelta(seconds=lead_s), state=state,
                    direction=direction, conviction=conviction, character="impulse",
                    expected_move_pct=4.0, horizon_min=30, reasons=[f"case:{c.case_id}"],
                    rule_version="t")


def test_binom_sf_exact():
    assert binom_sf(9, 10) == pytest.approx(11 / 1024)
    assert binom_sf(0, 10) == 1.0
    assert binom_sf(5, 0) == 1.0
    assert binom_sf(11, 10) == 0.0
    assert binom_sf(10, 10) == pytest.approx(1 / 1024)


def test_hit_rate_excludes_abstains_and_reports_coverage():
    cs = [case(i) for i in range(4)]
    ds = [dec(cs[0]), dec(cs[1], "down"), dec(cs[2], "none", "quiet", 0), dec(cs[3], state="quiet")]
    d = score_detail(ds, cs, "v")
    assert d.calls == 2 and d.hits == 1 and d.coverage == 0.5
    assert d.score.direction_hit_rate == 0.5 and d.score.n == 4


def test_no_calls_is_zero_and_never_beats():
    cs = [case(i) for i in range(3)]
    s = score([dec(c, "none", "quiet", 0) for c in cs], cs, "v")
    assert s.direction_hit_rate == 0 and not s.beats_coin_flip and not s.beats_follow_regime
    assert s.median_lead_s is None and s.false_alarm_rate == 0


def test_calibration_buckets_and_error():
    # 10 calls at conviction 80 (5 right) → pred .8 vs obs .5;
    # 10 at 55 (all right) → .55 vs 1; 3 at 90 → too few, n/a
    cs = [case(i) for i in range(23)]
    ds = ([dec(c, "up" if i < 5 else "down", conviction=80) for i, c in enumerate(cs[:10])]
          + [dec(c, "up", "watch", 55) for c in cs[10:20]]
          + [dec(c, "up", conviction=90) for c in cs[20:]])
    tab = calibration_table([(d, fwd_hit(d, c, 15, case_fwd)) for d, c in zip(ds, cs)])
    b = {x.lo: x for x in tab}
    assert b[70].n == 10 and b[70].mean_pred == pytest.approx(0.8) and b[70].observed == 0.5
    assert b[50].n == 10 and b[50].observed == 1.0 and b[50].enough
    assert b[85].n == 3 and not b[85].enough
    assert b[0].n == 0 and math.isnan(b[0].mean_pred)
    s = score(ds, cs, "v")
    assert s.calibration_error == pytest.approx((10 * 0.3 + 10 * 0.45) / 20)


def test_calibration_na_below_min_n():
    cs = [case(i) for i in range(4)]
    ds = [dec(c, conviction=80) for c in cs]
    d = score_detail(ds, cs, "v")
    assert d.calibration_error is None and math.isnan(d.score.calibration_error)
    assert all(not b.enough for b in d.buckets)
    assert calibration_error(d.buckets) is None


def test_false_alarm_rules():
    assert not is_false_alarm(dec(case(0, fwd15=2.0)), case(0, fwd15=2.0))
    assert is_false_alarm(dec(case(0)), case(0, fwd15=0.5))           # too small
    assert is_false_alarm(dec(case(0)), case(0, fwd15=-2.0))          # wrong way
    assert not is_false_alarm(dec(case(0), "down"), case(0, fwd15=-1.5))
    assert not is_false_alarm(dec(case(0)), case(0, fwd15=None, fwd30=1.2))   # 30m fallback
    assert is_false_alarm(dec(case(0)), case(0, fwd15=None, fwd30=None))      # no data
    cs = [case(0, fwd15=2.0), case(1, fwd15=0.1), case(2)]
    ds = [dec(cs[0]), dec(cs[1]), dec(cs[2], state="watch")]
    assert score(ds, cs, "v").false_alarm_rate == 0.5                 # watch not counted


def test_median_lead_over_gos():
    cs = [case(i) for i in range(3)]
    ds = [dec(cs[0], lead_s=60), dec(cs[1], lead_s=-120), dec(cs[2], lead_s=30)]
    assert score(ds, cs, "v").median_lead_s == 30


def test_stale_source_rate_and_cost_from_explanations():
    cs = [case(i) for i in range(2)]
    ex = [Explanation("XYZ", T0, EventType.EARNINGS, "beat", "up", 1, 1,
                      [Source("u", "p", T0, "q", True)], "explain_v1", "fake", 0.1,
                      cost_usd=0.02, dropped_sources=3),
          None]
    s = score([dec(c) for c in cs], cs, "v", explanations=ex)
    assert s.stale_source_rate == 0.75
    assert s.cost_per_case_usd == pytest.approx(0.01)


def test_beats_coin_flip_needs_significance():
    cs = [case(i) for i in range(20)]
    assert score([dec(c) for c in cs], cs, "v").beats_coin_flip                  # 20/20
    six = [dec(c, "up" if i < 6 else "down") for i, c in enumerate(cs[:10])]
    assert not score(six, cs[:10], "v").beats_coin_flip                          # 6/10


def test_beats_follow_regime_paired_sign_test():
    # regime says down on every case; the stock went up; rule says up → 12 discordant wins
    cs = [case(i, regime="down") for i in range(12)]
    d = score_detail([dec(c) for c in cs], cs, "v")
    assert d.discordant_wins == 12 and d.discordant_losses == 0
    assert d.score.beats_follow_regime and d.p_regime == pytest.approx(0.5 ** 12)
    # same calls as the regime → no discordant cases → cannot beat it
    cs2 = [case(i, regime="up") for i in range(12)]
    d2 = score_detail([dec(c) for c in cs2], cs2, "v")
    assert d2.discordant_wins == 0 and not d2.score.beats_follow_regime
    # explicit baseline decisions are used when given
    reg = regime_decisions(cs2)
    assert reg[0].direction == "up" and reg[0].rule_version == "baseline_regime"
    d3 = score_detail([dec(c, "down") for c in cs2], cs2, "v", regime=reg)
    assert d3.discordant_losses == 12 and not d3.score.beats_follow_regime
    # a version that abstains is neither a win nor a loss
    d4 = score_detail([dec(c, "none", "quiet", 0) for c in cs2], cs2, "v", regime=reg)
    assert d4.discordant_losses == 0 and d4.discordant_wins == 0


def test_regime_abstain_cases_are_not_free_wins():
    # regime abstains on every case: an always-calling version gets no "wins" from it
    cs = [case(i, regime=None) for i in range(20)]
    d = score_detail([dec(c) for c in cs], cs, "v")
    assert d.discordant_wins == 0 and not d.score.beats_follow_regime


def test_regime_abstains_when_unknown():
    cs = [case(0, regime=None), case(1, regime="none")]
    assert [r.direction for r in regime_decisions(cs)] == ["none", "none"]


def test_alignment_dict_and_mismatch():
    cs = [case(i) for i in range(3)]
    s = score({"c0": dec(cs[0]), "c2": dec(cs[2], "down")}, cs, "v")
    assert s.direction_hit_rate == 0.5
    with pytest.raises(ValueError, match="align"):
        score([dec(cs[0])], cs, "v")


def test_negatives_drive_false_alarms_and_precision():
    from dataclasses import replace
    pos = [case(i, fwd15=2.0) for i in range(4)]
    # negatives: direction = what the stock actually did afterwards
    neg = [replace(case(10 + i, direction="down", fwd15=-0.2), case_id=f"n{i}-N",
                   source="negative") for i in range(5)]
    cs = pos + neg
    ds = [dec(c) for c in pos] + [dec(neg[0]), dec(neg[1], state="watch"),
                                  dec(neg[2], "none", "quiet", 0), dec(neg[3], "down"),
                                  dec(neg[4], "none", "quiet", 0)]
    d = score_detail(ds, cs, "v")
    assert d.score.n == 9 and d.pos_n == 4 and d.neg_n == 5
    assert d.calls == 7 and d.hits == 5                   # 4 positives + neg[3] (down)
    assert d.neg_calls == 3 and d.neg_gos == 2
    assert d.score.false_alarm_rate == 0.4                # 2 gos on 5 negatives
    assert d.precision == pytest.approx(4 / 6)            # 4 of 6 gos were real moves
    assert d.gos == 4                                     # lead/gos over positives only


# ------------------------------------------------------------------ forward-return hit (review 2026-12-20)

def test_forward_hit_is_headline_and_label_hit_kept_as_circular():
    # labelled up, and the call says up — but the price fell after the decision
    cs = [case(i, direction="up", fwd15=-0.5, fwd30=-1.0) for i in range(4)]
    d = score_detail([dec(c) for c in cs], cs, "v")
    assert d.label_hit_rate == 1.0 and d.hits == 4             # circular: looks perfect
    assert d.fwd[15].rate == 0.0 and d.fwd[30].rate == 0.0     # forward: all wrong
    assert d.score.direction_hit_rate == 0.0 and not d.score.beats_coin_flip
    assert d.fwd[15].mean_signed_pct == pytest.approx(-0.5)


def test_beats_coin_and_regime_use_forward_hit():
    cs = [case(i, direction="down", regime="down", fwd15=1.0) for i in range(12)]
    d = score_detail([dec(c, "up") for c in cs], cs, "v")
    assert d.hits == 0                                        # wrong vs the label
    assert d.fwd[15].hits == 12 and d.score.beats_coin_flip   # right vs the price
    assert d.discordant_wins == 12 and d.score.beats_follow_regime


def test_unscorable_calls_left_out_of_forward_rate():
    cs = [case(0, fwd15=2.0), case(1, fwd15=None, fwd30=None)]
    d = score_detail([dec(c) for c in cs], cs, "v")
    assert d.calls == 2 and d.fwd[15].scorable == 1 and d.fwd[15].rate == 1.0


def test_flat_forward_return_is_a_miss():
    c = case(0, fwd15=0.0)
    assert fwd_hit(dec(c), c, 15, case_fwd) is False
    assert fwd_hit(dec(c, "none", "quiet", 0), c, 15, case_fwd) is None


class _B:
    def __init__(self, ts, close):
        self.ts, self.close = ts, close


def test_bars_forward_return_has_no_look_ahead():
    t = datetime(2026, 12, 18, 10, 0, tzinfo=ET)
    bars = [_B(t + timedelta(minutes=m), 100.0 + m) for m in range(-5, 40)]
    # price at t = close of the bar that ENDED by t (the 09:59 bar → 99), not the
    # 10:00 bar still forming; +15 → 10:14 bar (114)
    assert bars_forward_return(bars, 1, t, 15) == pytest.approx((114 / 99 - 1) * 100)
    assert bars_forward_return(bars, 1, t, 60) is None          # bars end before +60
    assert bars_forward_return(bars[6:], 1, t, 15) is None      # no price at t
    five = [_B(t + timedelta(minutes=m), 100.0 + m) for m in range(-10, 40, 5)]
    assert bars_forward_return(five, 5, t, 15) == pytest.approx((110 / 95 - 1) * 100)


def test_golden_forward_return_reads_case_bar_file(monkeypatch):
    from app.path_a.lab import golden
    t = datetime(2026, 12, 18, 10, 0, tzinfo=ET)
    doc = {"interval": "1min", "bars": [
        {"ts": (t + timedelta(minutes=m)).isoformat(), "open": 1, "high": 1, "low": 1,
         "close": 100.0 + m, "volume": 1} for m in range(-2, 20)]}
    monkeypatch.setattr(golden, "load_bar_file", lambda cid, *a, **k: doc)
    sc._case_bars.cache_clear()
    try:
        c = case(99)
        bars, iv = sc._case_bars(c.case_id)             # what golden_forward_return uses
        assert iv == 1
        r = bars_forward_return(bars, iv, t, 15)
        assert r == pytest.approx((114 / 99 - 1) * 100)
    finally:
        sc._case_bars.cache_clear()


def test_beats_momentum_paired_on_forward_hit():
    cs = [case(i, fwd15=1.0) for i in range(12)]
    mom = [dec(c, "down", "watch", 55) for c in cs]               # momentum wrong every time
    d = score_detail([dec(c) for c in cs], cs, "v", momentum=mom)
    assert d.momentum_wins == 12 and d.momentum_losses == 0 and d.beats_momentum
    assert d.momentum_fwd.rate == 0.0
    same = score_detail([dec(c) for c in cs], cs, "v", momentum=[dec(c) for c in cs])
    assert same.momentum_wins == 0 and not same.beats_momentum
    none = score_detail([dec(c) for c in cs], cs, "v")
    assert none.momentum_fwd is None and not none.beats_momentum
