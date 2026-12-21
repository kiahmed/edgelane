"""The Path A lab runner (spec §7.4, §13 P0, §14 "Golden set").

golden cases → tape replay (first detector fire) → Explanation (``fake`` replay of
what was knowable) → ``decide`` per rule variant → scorecard vs **decide**'s
baselines → markdown report at ``tests/research/path_a/report_<YYYYMMDD>.md``.

Offline by construction: the explain step runs the real ``research.Researcher``
pipeline (validator, §7.3 date check, contradiction rules, cost ledger) on a
``FakeBackend`` whose answer is built from the case's ``knowable`` items, and a date
"fetch" that only confirms times the golden set itself verified from a feed. Live
backends are for the forward shadow (§7.4: web search can't time-travel).

Look-ahead guards:
* the explain window and ``now`` are the detection time (or ``move_start`` with no
  tape); only items published before ``now`` are knowable (golden enforces
  "strictly before move_start");
* the breakout handed to ``decide`` is the **first** fire near the move in any
  direction, not tape's "first right-direction fire" (that one knows the answer);
* reaction profiles are learned **leave-one-out** — never on the case being scored.

Run: ``.venv/bin/python -m app.path_a.lab.run [--golden PATH] [--out DIR]``.
"""
from __future__ import annotations

import argparse
import asyncio
import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from ..contracts import Breakout, Decision, Explanation, GoldenCase, NewsItem
from ..prompts import DEFAULT_EXPLAIN, move_line, to_et
from ..research import FakeBackend, PageTime, Researcher
from .scorecard import CALIBRATION_MIN_N, Detail, score_detail

RESEARCH_DIR = Path(__file__).resolve().parents[3] / "tests" / "research" / "path_a"
PRE_TOL_MIN = 3.0
DEFAULT_IMPULSE_MIN = 30


# ------------------------------------------------------------------ explain replay

def _iso(dt: Optional[datetime]) -> str:
    return dt.isoformat() if dt else "unknown"


def best_knowable(items: Sequence[NewsItem], window_start: datetime,
                  now: datetime) -> Optional[NewsItem]:
    """The item a perfect searcher would cite: published in [window_start, now),
    highest relevance × novelty × credibility (ties → the earliest)."""
    pool = [i for i in items if i.published_at is not None
            and window_start <= i.published_at < now]
    if not pool:
        return None
    return sorted(pool, key=lambda i: (-(i.relevance * i.novelty * i.credibility),
                                       i.published_at))[0]


def replay_payload(case: GoldenCase, window_start: datetime, now: datetime) -> dict:
    """The strict-extract payload a grounded search *could* have returned at ``now``."""
    it = best_knowable(case.knowable, window_start, now)
    if it is None:
        return {"nothing_found": True, "cause": "no new catalyst in window",
                "event_type": "none", "direction": "none", "novelty": 0,
                "credibility": 0, "sources": []}
    srcs = [{"url": s.url, "publisher": s.publisher, "published_at": _iso(s.published_at),
             "quote": s.quote or it.headline} for s in it.sources if s.url]
    return {"nothing_found": False, "cause": it.headline,
            "event_type": it.event_type.value, "direction": it.direction,
            "novelty": it.novelty, "credibility": it.credibility, "sources": srcs}


def replay_fetch(case: GoldenCase) -> Callable[[str], Any]:
    """Date 'fetch' for replay: confirms a time only where golden verified it from a
    feed; everything else is 'page has no date' (→ unverified, §7.3)."""
    known = {s.url: s.published_at for it in case.knowable for s in it.sources
             if s.url and s.verified and s.published_at is not None}

    async def fetch(url: str) -> Optional[PageTime]:
        t = known.get(url)
        return PageTime(t, True, url) if t is not None else None
    return fetch


def _move_desc(case: GoldenCase, bo: Optional[Breakout]) -> str:
    """Code-written prose; no future data (only what the tape showed at detection)."""
    if bo is not None:
        mins = max(1.0, (bo.ts - bo.move_start).total_seconds() / 60.0)
        return move_line(case.ticker, bo.features.ret_pct, mins, bo.ts,
                         rel_volume=bo.features.rel_volume, session=bo.session)
    return f"{case.ticker} started a sharp move at {to_et(case.move_start):%H:%M} ET."


def _window_start(now: datetime) -> datetime:
    try:
        from ..decide import fresh_window_start    # decide's freshness rule (§7.3)
        return fresh_window_start(now)
    except Exception:
        return now - timedelta(minutes=60)


async def explain_case(case: GoldenCase, bo: Optional[Breakout] = None, *,
                       prompt_version: str = DEFAULT_EXPLAIN) -> Explanation:
    """Explanation for one case via the real pipeline on a knowable-only fake."""
    now = bo.ts if bo is not None else case.move_start
    ws = _window_start(now)
    payload = replay_payload(case, ws, now)
    r = Researcher({"fake": FakeBackend(payload=payload, note=payload["cause"])},
                   fetch=replay_fetch(case), clock=lambda: now)
    feed = [i for i in case.knowable if i.published_at is not None and i.published_at < now]
    return await r.explain(case.ticker, _move_desc(case, bo), ws, "fake", now=now,
                           prompt_version=prompt_version, feed=feed)


# ------------------------------------------------------------------ tape replay

@dataclass
class TapeRow:
    case_id: str
    replayed: bool
    first_fire: Optional[Breakout]
    detect_lag_s: Optional[float]          # first fire − move_start (any direction)
    right_dir_lag_s: Optional[float]       # tape's own metric (first right-direction fire)
    false_fires: int = 0
    interval: Optional[str] = None         # bar size replayed ("1min" | "5min" | "15min")


def first_fire(case: GoldenCase, breakouts: Sequence[Breakout]) -> Optional[Breakout]:
    """First fire in [move_start − 3 min, move_start + impulse], any direction."""
    lo = case.move_start - timedelta(minutes=PRE_TOL_MIN)
    hi = case.move_start + timedelta(minutes=max(5, case.peak_min or DEFAULT_IMPULSE_MIN))
    fires = sorted((b for b in breakouts if lo <= b.ts <= hi), key=lambda b: b.ts)
    return fires[0] if fires else None


def tape_rows(cases: Sequence[GoldenCase],
              held_ids: Optional[frozenset[str]] = None) -> tuple[list[TapeRow], Any]:
    """Rows per case + tape's summary; with ``held_ids``, the summary is a
    ``(held_out, in_sample)`` pair."""
    """Replay each case's bars through tape's detector (None-safe if tape is absent)."""
    try:
        from .replay import replay_case, summarise
    except Exception:
        empty = [TapeRow(c.case_id, False, None, None, None) for c in cases]
        return empty, ((None, None) if held_ids is not None else None)
    rows, results = [], []
    for c in cases:
        try:
            r = replay_case(c)
        except Exception:
            r = None
        if r is None:
            rows.append(TapeRow(c.case_id, False, None, None, None))
            continue
        results.append(r)
        ff = first_fire(c, r.breakouts)
        rows.append(TapeRow(c.case_id, True, ff,
                            (ff.ts - c.move_start).total_seconds() if ff else None,
                            r.detect_lag_s, r.false_fires,
                            getattr(r, "interval", "1min")))
    def summ(ids: Optional[frozenset[str]]):
        rs = [r for r in results if ids is None or r.case_id in ids]
        n = len(cases) if ids is None else len(ids)
        return summarise(rs, n_cases=n) if rs else None

    if held_ids is None:
        return rows, summ(None)
    in_ids = frozenset(c.case_id for c in cases) - held_ids
    return rows, (summ(held_ids), summ(in_ids))


# ------------------------------------------------------------------ variants

Variant = Callable[[GoldenCase, Optional[Breakout], Optional[Explanation], Any], Decision]


#: Replay timestamps are exact, so any clock skew allowance is look-ahead (review,
#: 2026-12-20): every decide call the lab makes passes these settings.
LAB_DECIDE_SETTINGS = {"clock_skew_min": 0}


def _decide(case, bo, ex, profiles) -> Decision:
    from ..decide import decide_case
    return decide_case(case, breakout=bo, explanation=ex, profiles=profiles,
                       settings=dict(LAB_DECIDE_SETTINGS))


VARIANTS: dict[str, Variant] = {
    "": lambda c, bo, ex, p: _decide(c, bo, ex, p),                 # full: tape + explain
    "/no-tape": lambda c, bo, ex, p: _decide(c, None, ex, p),
    "/no-explain": lambda c, bo, ex, p: _decide(c, bo, None, p),
}


def loo_profiles(cases: Sequence[GoldenCase],
                 held_out_ids: frozenset[str] = frozenset()) -> list[Any]:
    """Reaction profiles per case, never learned on the case itself (None if taxonomy
    is unavailable). Trained on **positives** only (a profile is the history of moves
    that happened). In-sample cases: leave-one-out over in-sample positives.
    Held-out cases: all in-sample positives — nothing from the held-out dates."""
    try:
        from ..taxonomy import learn_profiles
    except Exception:
        return [None] * len(cases)
    from .scorecard import is_negative
    train_pos = [(j, c) for j, c in enumerate(cases)
                 if not is_negative(c) and c.case_id not in held_out_ids]
    held_profile = None
    out = []
    for i, c in enumerate(cases):
        if c.case_id in held_out_ids:
            if held_profile is None:
                held_profile = learn_profiles([t for _, t in train_pos])
            out.append(held_profile)
        else:
            out.append(learn_profiles([t for j, t in train_pos if j != i]))
    return out


def split_cases(cases: Sequence[GoldenCase]) -> tuple[list[GoldenCase], list[GoldenCase], str]:
    """(in_sample, held_out, label) by tape's time split (``replay.split_cases``,
    positives and negatives alike, no date on both sides). Without it, everything
    is reported as one unsplit set, labelled so."""
    try:
        from .replay import HELD_OUT_FROM, split_cases as _split
    except Exception:
        return [], list(cases), "no time split available — all cases, detector tuned on them"
    ins, held = _split(list(cases))
    return list(ins), list(held), f"held-out = move_start on/after {HELD_OUT_FROM:%Y-%m-%d} ET"


# ------------------------------------------------------------------ the run

@dataclass
class LabResult:
    cases: list[GoldenCase]
    details: dict[str, Detail]                       # version → held-out scorecard (headline)
    decisions: dict[str, list[Decision]]
    explanations: list[Explanation]
    tape: list[TapeRow]
    tape_summary: Any = None
    report: str = ""
    path: Optional[Path] = None
    errors: list[str] = field(default_factory=list)
    details_in_sample: dict[str, Detail] = field(default_factory=dict)
    split_label: str = ""
    n_in_sample: int = 0
    n_held_out: int = 0
    tape_summary_in_sample: Any = None
    held_ids: frozenset = frozenset()


async def run_lab_async(cases: Optional[Sequence[GoldenCase]] = None, *,
                        prompt_version: str = DEFAULT_EXPLAIN, seed: int = 0,
                        use_tape: bool = True,
                        fwd: Optional[Callable[[GoldenCase, datetime, int], Optional[float]]] = None,
                        bars: Optional[dict[str, Sequence[Any]]] = None) -> LabResult:
    """Replay every case, score variants + baselines on held-out and in-sample.

    ``bars`` (case_id → bars) feeds the tape-momentum baseline; default = the case
    bar files. ``fwd`` overrides the forward-return source (tests)."""
    if cases is None:
        from .golden import load_golden          # positives + negatives
        cases = load_golden()
    cases = list(cases)
    ins, held, split_label = split_cases(cases)
    held_ids = frozenset(c.case_id for c in held)
    from ..decide import RULE_VERSION
    from .baselines import BASELINES, MOMENTUM_VERSION, REGIME_VERSION, run_baseline

    if use_tape:
        tape, (tsum, tsum_in) = tape_rows(cases, held_ids)
    else:
        tape, tsum, tsum_in = [TapeRow(c.case_id, False, None, None, None) for c in cases], None, None
    bos = [t.first_fire for t in tape]
    exps = [await explain_case(c, bo, prompt_version=prompt_version)
            for c, bo in zip(cases, bos)]
    profiles = loo_profiles(cases, held_ids)

    decisions: dict[str, list[Decision]] = {}
    errors: list[str] = []
    for suffix, fn in VARIANTS.items():
        name = RULE_VERSION + suffix + ("" if suffix == "/no-explain" else f"+{prompt_version}")
        out = []
        for c, bo, ex, p in zip(cases, bos, exps, profiles):
            try:
                out.append(fn(c, bo, ex, p))
            except Exception as e:  # a rule bug on one case must not kill the lab
                errors.append(f"{name} {c.case_id}: {type(e).__name__}: {e}")
                out.append(_abstain(c, name))
        decisions[name] = out
    if bars is None:
        from .scorecard import _case_bars
        bars = {c.case_id: _case_bars(c.case_id)[0] for c in cases}
    # Tape momentum at each rule's OWN decision timestamps (reviewer, 2026-12-20).
    momentum: dict[str, list[Decision]] = {}
    for name, ds in decisions.items():
        momentum[name] = run_baseline(MOMENTUM_VERSION, cases, bars=bars,
                                      at={c.case_id: d.ts for c, d in zip(cases, ds)})
    full = RULE_VERSION + f"+{prompt_version}"   # decide-v1 + explain (the headline)
    for b in BASELINES:
        decisions[b] = (momentum[full] if b == MOMENTUM_VERSION
                        else run_baseline(b, cases, seed=seed))
    for b in BASELINES:
        momentum.setdefault(b, momentum[full])

    def scored(subset_ids: frozenset[str]) -> dict[str, Detail]:
        idx = [i for i, c in enumerate(cases) if c.case_id in subset_ids]
        sub = [cases[i] for i in idx]
        if not sub:
            return {}
        reg = [decisions[REGIME_VERSION][i] for i in idx]
        out = {}
        for name, ds in decisions.items():
            uses_ex = not name.startswith("baseline") and "/no-explain" not in name
            out[name] = score_detail([ds[i] for i in idx], sub, name,
                                     explanations=[exps[i] for i in idx] if uses_ex else None,
                                     regime=reg, fwd=fwd,
                                     momentum=[momentum[name][i] for i in idx])
        return out

    res = LabResult(cases, scored(held_ids), decisions, exps, tape, tsum, errors=errors,
                    details_in_sample=scored(frozenset(c.case_id for c in ins)),
                    split_label=split_label, n_in_sample=len(ins), n_held_out=len(held),
                    tape_summary_in_sample=tsum_in, held_ids=held_ids)
    return res


def _abstain(c: GoldenCase, version: str) -> Decision:
    return Decision(ticker=c.ticker, ts=c.move_start, state="quiet", direction="none",
                    conviction=0, character="unclear", expected_move_pct=0.0,
                    horizon_min=0, reasons=[f"case:{c.case_id}", "rule error"],
                    rule_version=version)


def run_lab(cases: Optional[Sequence[GoldenCase]] = None, *,
            out_dir: Optional[Path] = None, today: Optional[date] = None,
            write: bool = True, **kw) -> LabResult:
    """Sync wrapper: run, render, and (optionally) write the report."""
    res = asyncio.run(run_lab_async(cases, **kw))
    today = today or date.today()
    res.report = render_report(res, today)
    if write:
        d = Path(out_dir) if out_dir else RESEARCH_DIR
        d.mkdir(parents=True, exist_ok=True)
        res.path = d / f"report_{today:%Y%m%d}.md"
        res.path.write_text(res.report, encoding="utf-8")
    return res


# ------------------------------------------------------------------ report

def _pct(x: Optional[float]) -> str:
    return "—" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{100 * x:.1f} %"


def _num(x: Optional[float], nd: int = 0, unit: str = "") -> str:
    return "—" if x is None else f"{x:.{nd}f}{unit}"


def _p(x: float) -> str:
    return f"{x:.3f}" if x >= 0.001 else "<0.001"


def _score_table(L: list[str], details: dict[str, Detail]) -> None:
    L.append("| version | n (pos/neg) | calls (coverage) | **hit +15m fwd** (scorable) | "
             "hit +30m fwd | mean +15m in call dir. | acc. (abstain = miss) | "
             "p vs 50 % (continuation-selected set) | > 50 % | "
             "**vs tape momentum W/L (p)** | **beats momentum** | "
             "vs regime W/L (p) | beats regime | hit vs labelled move (circular) | "
             "calib. err | calls on neg | go pos / neg | false alarm | "
             "precision | median lead | stale src | cost/case |")
    L.append("|" + "---|" * 22)
    for name, d in details.items():
        s = d.score
        f15, f30 = d.fwd.get(15), d.fwd.get(30)
        L.append(
            f"| `{name}` | {s.n} ({d.pos_n}/{d.neg_n}) | {d.calls} ({_pct(d.coverage)}) | "
            f"**{_pct(f15.rate if f15 else None)}** ({f15.scorable if f15 else 0}) | "
            f"{_pct(f30.rate if f30 else None)} | "
            f"{_signed(f15.mean_signed_pct if f15 else None)} | "
            f"{_pct(f15.hits / s.n if (f15 and s.n) else None)} | "
            f"{_p(d.p_coin)} | "
            f"{'yes' if s.beats_coin_flip else 'no'} | "
            f"{d.momentum_wins}/{d.momentum_losses} ({_p(d.p_momentum)}) | "
            f"**{'yes' if d.beats_momentum else 'no'}** | "
            f"{d.discordant_wins}/{d.discordant_losses} ({_p(d.p_regime)}) | "
            f"{'yes' if s.beats_follow_regime else 'no'} | {_pct(d.label_hit_rate)} | "
            f"{_calib(d)} | "
            f"{d.neg_calls} | {d.gos} / {d.neg_gos} | "
            f"{_pct(s.false_alarm_rate) if d.neg_n else '—'} | "
            f"{_pct(d.precision)} | {_num(s.median_lead_s, 0, ' s')} | "
            f"{_pct(s.stale_source_rate)} | ${s.cost_per_case_usd:.4f} |")
    L.append("")


def _calib(d: Detail) -> str:
    """Calibration error, or n/a when no bucket has CALIBRATION_MIN_N calls."""
    return "n/a (n too small)" if d.calibration_error is None else f"{d.calibration_error:.3f}"


def _fph(bi: dict) -> Optional[float]:
    """False fires per quiet hour (tape's field, else false_fires / quiet_h)."""
    v = bi.get("false_fires_per_quiet_hour")
    if v is None and bi.get("quiet_h"):
        v = (bi.get("false_fires") or 0) / bi["quiet_h"]
    return v


def _cnt(v: Any) -> str:
    return "—" if v is None else str(v)


def _signed(x: Optional[float]) -> str:
    return "—" if x is None else f"{x:+.2f} %"


def _tape_section(L: list[str], res: "LabResult") -> None:
    """Held-out tape numbers, led by the false-fire side (lead, 2026-12-20)."""
    L.append("## Tape replay (detector)")
    L.append("")
    L.append(f"**{detector_verdict(res)}**")
    L.append("")
    ts = res.tape_summary
    by_iv = dict(getattr(ts, "by_interval", None) or {})
    rep = [t for t in res.tape if t.replayed and (not res.held_ids or t.case_id in res.held_ids)]
    ivs = sorted({t.interval or "1min" for t in rep} | set(by_iv),
                 key=lambda k: int("".join(ch for ch in k if ch.isdigit()) or 0))
    L.append("Held-out dates only. Detector thresholds were tuned on the in-sample dates "
             "(5/15-min bars); the held-out dates are mostly 1-min bars.")
    try:
        from .replay import HELD_OUT_NOTE
        L.append("")
        L.append(f"> {' '.join(str(HELD_OUT_NOTE).split())}")
    except Exception:
        pass
    L.append("")
    for iv in ivs:
        bi = by_iv.get(iv, {})
        L.append(f"- **{iv}: fired on {_cnt(bi.get('neg_fires'))}/{_cnt(bi.get('n_neg'))} "
                 f"negatives ({_pct(bi.get('neg_fire_rate'))}) · "
                 f"{_num(_fph(bi), 2)} false fires per quiet hour**")
    L.append("")
    L.append("| bars | positives | negatives | neg fire rate | false fires / quiet h | "
             "hit-rate (right dir) | median lag | p95 lag | move left at fire | "
             "fire → peak | fire → +30 min | wrong-dir fires | late fires | "
             "precision (set-mix, not live) | first fire near move, any dir (lab) |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for iv in ivs:
        bi = by_iv.get(iv, {})
        rows = [t for t in rep if (t.interval or "1min") == iv]
        ff = sum(1 for t in rows if t.detect_lag_s is not None)
        L.append(f"| {iv} | {_cnt(bi.get('n'))} | {_cnt(bi.get('n_neg'))} | "
                 f"{_pct(bi.get('neg_fire_rate'))} | {_num(_fph(bi), 2)} | "
                 f"{_pct(bi.get('hit_rate'))} | {_num(bi.get('median_lag_s'), 0, ' s')} | "
                 f"{_num(bi.get('p95_lag_s'), 0, ' s')} | {_pct(bi.get('median_move_left'))} | "
                 f"{_signed(bi.get('median_fwd_to_peak_pct'))} | "
                 f"{_signed(bi.get('median_fwd_30m_pct'))} | "
                 f"{_cnt(bi.get('wrong_dir_fires'))} | {_cnt(bi.get('late_fires'))} | "
                 f"{_pct(bi.get('precision'))} | {ff}/{len(rows)} |")
    L.append("")
    L.append("*Precision* = hits ÷ (hits + negative fires) on this set's mix of moves and "
             "fizzles — not a live rate, which depends on how often fizzles happen. "
             "*Move left at fire*: share of the move-start→peak move still ahead when the "
             "detector fired (median over hits); *fire → peak / +30 min*: % from the fire "
             "bar's close in the move's direction (medians over hits). Lag is quantised to "
             "the bar (detection = bar close).")
    ti = res.tape_summary_in_sample
    if ti is not None:
        parts = [f"{iv}: hit-rate {_pct(b.get('hit_rate'))}, neg fire rate "
                 f"{_pct(b.get('neg_fire_rate'))}, precision {_pct(b.get('precision'))}"
                 for iv, b in (getattr(ti, "by_interval", None) or {}).items()]
        L.append("")
        L.append("- *in-sample (tuned here, not a result)*: " + ("; ".join(parts) or "—"))
    L.append("")


NEG_FIRE_TARGET = 0.10      # tape's tuning objective: negative-fire rate ≤ 10 %


def detector_verdict(res: "LabResult", iv: str = "5min") -> str:
    """The reviewer's detector line (2026-12-20), numbers from this run.

    The held-out 5-min row is the only clean out-of-sample one (same bar size the
    thresholds were tuned on, different dates)."""
    bi = dict((getattr(res.tape_summary, "by_interval", None) or {}).get(iv) or {})
    nf, nn, rate = bi.get("neg_fires"), bi.get("n_neg"), bi.get("neg_fire_rate")
    left = bi.get("median_move_left")
    if not nn:
        return ("The detector is not validated against its objective: there is no clean "
                f"out-of-sample row (held-out {iv}) in this run. Forward shadow data is "
                "required before the detector gates anything.")
    meets = rate is not None and rate <= NEG_FIRE_TARGET
    s = (f"The detector is {'not ' if not meets else ''}validated against its objective"
         f"{':' if not meets else ' on its negative-fire target:'} the only clean "
         f"out-of-sample row (held-out {iv}) fires on {nf}/{nn} fizzled moves "
         f"({_pct(rate)}) against the ≤ {NEG_FIRE_TARGET:.0%} target")
    if left is not None:
        s += (f", and fires often come after most of the move ({_pct(left)} of the move "
              f"left, held-out {iv})")
    return s + ". Forward shadow data is required before the detector gates anything."


def decide_verdict(res: "LabResult") -> str:
    """The reviewer's decide-v1 line (2026-12-20), numbers from this run."""
    full = next((k for k in res.details if not k.startswith("baseline") and "/" not in k), None)
    if full is None:
        return "decide-v1: not scored in this run."
    d = res.details[full]
    gos = d.gos + d.neg_gos
    wl = f"W/L {d.momentum_wins}/{d.momentum_losses}, p = {_p(d.p_momentum)}"
    mom = (f"beats tape momentum at +15 min ({wl})" if d.beats_momentum
           else f"not proven better than tape momentum at +15 min ({wl})")
    reg = ("beats follow-the-regime" if d.score.beats_follow_regime
           else "not proven better than follow-the-regime")
    few = f"; too few go calls ({gos}) to judge" if gos < 30 else ""
    return f"`{full}`: {mom}; {reg}{few}."


def render_report(res: LabResult, today: date) -> str:
    cases = res.cases
    L: list[str] = []
    L.append(f"# Path A lab report — {today:%Y-%m-%d}")
    L.append("")
    L.append("Generated by `app/path_a/lab/run.py` (spec §7.4, §13 P0). Offline replay: "
             "explanations come from a deterministic fake built from what was knowable "
             "at detection time, through the real validator + §7.3 date check. Live "
             "web search is tested forward (shadow), not here.")
    L.append("")
    L.append("> **Limits — read before any number below.**")
    L.append("> - Golden headlines get their direction from keywords, and every knowable "
             "item is provider-dated (`golden` origin = verified). So lab conviction is "
             "keyword-based with every item verified. Live will differ: an LLM explain "
             "call, sources verified by page fetch or the feed cross-check.")
    L.append("> - The detector was tuned on the in-sample dates (5/15-min bars) and is "
             "tested on the held-out dates (mostly 1-min bars): a different bar size as "
             "well as different days.")
    L.append("> - The held-out set is small: a few dozen calls at most, so every rate "
             "has a wide interval.")
    L.append("> - Hit-rate counts only the cases a version called; compare versions on "
             "*coverage* and *acc. (abstain = miss)* too — the coin always calls, "
             "follow-regime abstains on ~40 %.")
    L.append("> - The headline hit-rate is the **forward return** from the decision time "
             "(+15 min; +30 min shown). The old hit vs the labelled move is circular (the "
             "label is the move the case was picked for) and is shown only for comparison.")
    L.append("> - The set is selected on big moves, so plain continuation beats 50 %. The "
             "bar is **tape momentum** (last 5 min direction at the rule's own decision "
             "times), scored the same way; *beats 50 %* is shown but is not a result.")
    L.append("> - Calibration needs ≥ "
             f"{CALIBRATION_MIN_N} calls per conviction bucket; below that it is n/a and "
             "must not be used to rank versions.")
    L.append("")
    L.append("## Conclusion")
    L.append("")
    L.append(f"- {detector_verdict(res)}")
    L.append(f"- {decide_verdict(res)}")
    L.append("")
    # --- golden set
    from .scorecard import is_negative
    pos = [c for c in cases if not is_negative(c)]
    negs = [c for c in cases if is_negative(c)]
    L.append("## Golden set")
    L.append("")
    by_src = Counter(c.source or "?" for c in pos)
    by_sess = Counter(c.session for c in pos)
    by_dir = Counter(c.direction for c in pos)
    no_news = sum(1 for c in pos if not c.knowable or c.event_type.value == "none")
    L.append(f"- **{len(pos)} positives** (moves that reached the threshold) · sources: "
             + ", ".join(f"{k} {v}" for k, v in by_src.most_common()))
    L.append("- sessions: " + ", ".join(f"{k} {v}" for k, v in by_sess.most_common())
             + " · direction: " + ", ".join(f"{k} {v}" for k, v in by_dir.most_common()))
    L.append(f"- no-headline cases (event type none or empty `knowable`): {no_news}")
    ets = Counter(c.event_type.value for c in pos)
    L.append("- event types: " + ", ".join(f"{k} {v}" for k, v in ets.most_common()))
    L.append(f"- **{len(negs)} negatives** (breakouts that fizzled; `direction` = what "
             "the stock did next)")
    L.append(f"- split: {res.split_label} · in-sample {res.n_in_sample} cases, "
             f"held-out {res.n_held_out} cases (positives + negatives)")
    L.append("")
    # --- scorecards
    L.append("## Scorecard — held-out dates (headline)")
    L.append("")
    _score_table(L, res.details)
    L.append("Definitions: scored on positives + negatives together. A *call* is state "
             "watch/go with a direction; abstains are excluded from hit-rate (coverage "
             "shows how often a version spoke). **Headline hit = forward return**: the "
             "sign of the price change from the decision time to +15 min (and +30 min), "
             "price = close of the last bar that had ended by then (no look-ahead), "
             "matching the call; a flat return is a miss; *scorable* = calls whose bars "
             "reach +15 min. *Mean +15m in call dir.*: average return signed by the call. "
             "*Hit vs labelled move (circular)*: call == the case's labelled direction — "
             "kept for comparison only, since the label is the move the case was picked "
             "for. *acc. (abstain = miss)* = +15m forward hits ÷ all cases, so a "
             "version can't look good by staying quiet. *p vs 50 % (continuation-selected "
             "set)*: one-sided exact binomial on +15m forward hits / scorable calls vs 0.5 — "
             "the set is picked on big moves, so plain continuation clears 50 %; it is not "
             "the bar. **vs tape momentum (the bar)**: exact sign test against "
             "`baseline_tape_momentum` (direction of the last 5 min of completed bars) taken "
             "at the version's own decision timestamps, on cases where both made a scorable "
             "call and exactly one was right at +15m. *vs regime*: exact sign test on the "
             "cases where both the version and follow-regime made a scorable call and exactly "
             "one of them was right at +15m, each from its own decision time "
             "(W/L = those cases). Beats = p < 0.05. *Calib. err*: vs +15m forward hits, over "
             f"conviction buckets with ≥ {CALIBRATION_MIN_N} calls; n/a below that — don't "
             "rank versions by it at this n. *False alarm*: `go` on a negative / "
             "negatives. *Precision*: gos on positives / all gos. *Lead*: move_start − "
             "decision time over gos on positives (negative = after the move began). "
             "*Stale src*: cited sources dropped by the §7.3 window check.")
    L.append("")
    full = next((k for k in res.details if not k.startswith("baseline") and "/" not in k), None)
    if full:
        L.append(f"### Calibration — `{full}` (held-out)")
        L.append("")
        L.append(f"Observed = +15m forward hit-rate. Buckets with fewer than "
                 f"{CALIBRATION_MIN_N} scorable calls show n/a.")
        L.append("")
        L.append("| conviction | n | mean predicted | observed hit-rate |")
        L.append("|---|---|---|---|")
        for b in res.details[full].buckets:
            ok = b.n >= CALIBRATION_MIN_N
            L.append(f"| {b.lo}–{b.hi - 1} | {b.n} | {_pct(b.mean_pred) if ok else 'n/a'} | "
                     f"{_pct(b.observed) if ok else 'n/a'} |")
        L.append("")
    if res.details_in_sample:
        L.append("## In-sample dates — LOO, not time-ordered — NOT a result")
        L.append("")
        L.append("The detector thresholds were tuned on these dates, and reaction profiles "
                 "are leave-one-out over in-sample positives (a case can learn from later "
                 "dates), so these numbers are optimistic by construction; shown only to "
                 "compare with held-out.")
        L.append("")
        _score_table(L, res.details_in_sample)
    # --- explain replay
    exps = res.explanations
    if exps:
        L.append("## Explain step (fake replay of what was knowable, all dates)")
        L.append("")
        nf = sum(e.nothing_found for e in exps)
        err = sum(1 for e in exps if e.error)
        kept = sum(len(e.sources) for e in exps)
        ver = sum(1 for e in exps for s in e.sources if s.verified)
        drop = sum(e.dropped_sources for e in exps)
        L.append(f"- nothing-new answers: {nf}/{len(exps)} · errors: {err}")
        fm = sum(1 for e in exps for s in e.sources if getattr(s, "origin", None) == "feed_match")
        L.append(f"- sources kept {kept} (verified {ver}, unverified {kept - ver}) · "
                 f"dropped as stale {drop}")
        L.append(f"- of the verified: {fm} added from a matching feed headline "
                 "(`feed_match`: names the ticker, same direction, provider time in window)")
        fl = Counter(f.split(":")[0] for e in exps for f in e.flags)
        if fl:
            L.append("- validator flags: " + ", ".join(f"{k} {v}" for k, v in fl.most_common()))
        L.append("")
    # --- tape
    _tape_section(L, res)
    # --- caveats
    L.append("## Caveats")
    L.append("")
    L.append("- Small n: the significance tests are exact but underpowered; \"no\" "
             "often means \"not proven yet\", not \"worse\".")
    L.append("- The explain replay is an upper bound on search quality (it always "
             "finds the best knowable item); real grounded search is measured forward.")
    L.append("- Reaction profiles: in-sample cases learn leave-one-out on in-sample "
             "positives; held-out cases use in-sample positives only. The regime label is "
             "QQQ vs its prior close as of move_start (no look-ahead; golden, 2026-12-20).")
    L.append("- Negatives are breakouts that fizzled; scoring hit-rate over positives + "
             "negatives removes most of the \"every case is a real move\" selection "
             "bias, but the negatives were mined with one rule (≥ 1.5 % in 10 min on "
             "≥ 2× volume), so other kinds of false fire are not represented.")
    if res.errors:
        L.append(f"- {len(res.errors)} rule errors (scored as abstain): "
                 + "; ".join(res.errors[:5]))
    L.append("")
    return "\n".join(L)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Path A P0 lab runner (offline)")
    ap.add_argument("--golden", type=Path, default=None, help="golden JSONL (default golden_v1)")
    ap.add_argument("--out", type=Path, default=None, help="report directory")
    ap.add_argument("--no-tape", action="store_true", help="skip the tape replay")
    a = ap.parse_args(argv)
    cases = None
    if a.golden:
        from .golden import load_cases
        cases = load_cases(a.golden)
    res = run_lab(cases, out_dir=a.out, use_tape=not a.no_tape)
    print(f"wrote {res.path} ({len(res.cases)} cases; {res.split_label}; "
          f"headline = held-out {res.n_held_out})")
    for name, d in res.details.items():
        s = d.score
        print(f"  {name:40s} fwd+15m hit {s.direction_hit_rate:.3f} on "
              f"{d.fwd[15].scorable if d.fwd else 0}/{d.calls} calls · "
              f"coin {s.beats_coin_flip} · regime {s.beats_follow_regime}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
