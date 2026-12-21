"""Build the Path A golden set v1 (docs/simmer_path_a_spec.md §7.4) — read-only.

  .venv/bin/python tools/path_a_golden_build.py            # full build
  .venv/bin/python tools/path_a_golden_build.py --dry      # detect + label, no news, no files
  .venv/bin/python tools/path_a_golden_build.py --target 150 --cap 5

Writes ``tests/research/path_a/golden_v1.jsonl``, ``golden_v1_neg.jsonl`` and
``tests/research/path_a/bars/*.json.gz``.

Sources, all reads: Path B's graded overnight analyses (Supabase GET), Simmer's tickers
(``simmer_tickers_setup``), Tradier daily history + timesales (production market-data
token, ≤ 2 req/s, cached in ``tests/research/.cache/path_a/``), Finnhub's earnings
calendar, and dated headlines from v1's ``simmer_news`` fetchers (Alpaca → Finnhub).
Nothing is written anywhere except the files above and the gitignored cache.

Pipeline: universe → daily bars → candidate days (≥ 3 % vs the prior close, or a ≥ 3 %
day range, or a Path B seed) → finest intraday interval that covers the day → move
(gap detector, else intraday detector) → labels (``app.path_a.lab.golden``) → selection
(cap per ticker, 1-min cases first) → knowable headlines (strictly before move_start)
→ event type label → JSONL + bar files.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

# `python tools/path_a_golden_build.py` puts tools/ on sys.path, not the backend root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.path_a.contracts import Bar, EventType, GoldenCase, NewsItem  # noqa: E402
from app.path_a.lab import golden as G  # noqa: E402
from app.path_a.lab.sources import earnings as E  # noqa: E402
from app.path_a.lab.sources import news as N  # noqa: E402
from app.path_a.lab.sources import path_b as PB  # noqa: E402
from app.path_a.lab.sources.tradier_bars import INTERVALS, DailyBar, TradierBars  # noqa: E402

# Measured 2026-12-20 (see sources/tradier_bars.py): earliest start each interval serves.
INTERVAL_FROM = {"1min": date(2026, 12, 9), "5min": date(2026, 11, 3),
                 "15min": date(2026, 10, 23)}
CASE_FROM = date(2026, 10, 23)
CASE_TO = date(2026, 12, 18)
INDEXES = {"SPY", "QQQ", "VIX", "VIX3M", "SPX", "NDX", "RUT", "DJX", "IWM", "DIA"}
MIN_DOLLAR_VOL = 300e6                 # median daily $ volume — "liquid names"
KNOWABLE_LOOKBACK_H = 24
KNOWABLE_MAX = 12                      # headlines naming the ticker
TAGGED_MAX = 4                         # + latest symbol-tagged, not-named headlines
POST_WINDOW_H = 2
BASELINE_DAYS = 10
BAR_PRE_MIN = 120


@dataclass
class Built:
    ticker: str
    day: date
    interval: str
    move: G.Move
    labels: G.Labels
    prev_close: float
    bars: list[Bar]
    seed: Optional[PB.PathBSeed] = None
    earnings: bool = False
    prior_days: list[list[Bar]] = field(default_factory=list)
    negative: bool = False


def _at(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=G.ET)


def covers(bars: list[Bar], day: date) -> bool:
    """The series holds ``day``'s whole regular session (first bar ≤ 09:35, last ≥ 15:45)."""
    day_bars = [b for b in bars if b.ts.date() == day]
    return bool(day_bars) and day_bars[0].ts <= _at(day, 9, 35) and day_bars[-1].ts >= _at(day, 15, 45)


def candidate_days(daily: list[DailyBar], lo: date, hi: date, thr: float) -> set[date]:
    out = set()
    for prev, d in zip(daily, daily[1:]):
        if not (lo <= d.day <= hi) or prev.close <= 0:
            continue
        vs_prev = max(abs(d.open / prev.close - 1), abs(d.high / prev.close - 1),
                      abs(d.low / prev.close - 1)) * 100
        rng = (d.high / d.low - 1) * 100 if d.low > 0 else 0
        if vs_prev >= thr or rng >= thr:
            out.add(d.day)
    return out


def detect(ticker: str, day: date, prev_day: date, prev_close: float,
           series: dict[str, list[Bar]]) -> Optional[tuple[str, G.Move, G.Labels, list[Bar]]]:
    for iv in INTERVALS:
        bars = [b for b in series.get(iv, []) if _at(prev_day, 4) <= b.ts <= _at(day, 20)]
        if not covers(bars, day):
            continue
        mv = (G.find_gap_move(bars, prev_close, scan_from=_at(prev_day, 16),
                              scan_to=_at(day, 16))
              or G.find_intraday_move(bars, scan_from=_at(day, 9, 30), scan_to=_at(day, 16)))
        if mv is None:
            return None
        try:
            lab = G.label_move(bars, mv, close_ts=_at(day, 16), interval_min=int(iv[:-3]))
        except ValueError:
            return None
        return iv, mv, lab, bars
    return None


def pick_knowable(items: list[NewsItem]) -> list[NewsItem]:
    """Every headline naming the ticker, plus the ``TAGGED_MAX`` latest symbol-tagged
    ones (the noise a live engine would also see), capped at ``KNOWABLE_MAX`` latest."""
    named = [n for n in items if n.relevance >= N.RELEVANCE_NAMED]
    tagged = [n for n in items if N.RELEVANCE_TAGGED <= n.relevance < N.RELEVANCE_NAMED]
    keep = sorted(named[-KNOWABLE_MAX:] + tagged[-TAGGED_MAX:],
                  key=lambda n: (n.published_at, n.headline))
    return keep[-(KNOWABLE_MAX + TAGGED_MAX):]


NEWS_CACHE = Path(__file__).resolve().parents[1] / "tests" / "research" / ".cache" / "path_a" / "news"


async def cached_news(hf, ticker: str, start: datetime, end: datetime) -> list[dict]:
    """Headline fetch with a local JSON cache (gitignored) so rebuilds don't re-hit
    Alpaca/Finnhub. Throttled to ≤ 1 fetch/s when it does go out."""
    key = f"{ticker}_{start:%Y%m%dT%H%M}_{end:%Y%m%dT%H%M}.json"
    p = NEWS_CACHE / key
    if p.exists():
        rows = json.loads(p.read_text())
        for r in rows:
            r["published_at"] = datetime.fromisoformat(r["published_at"]) if r.get("published_at") else None
        return rows
    arts = await hf.fetch(ticker, start, end)
    await asyncio.sleep(1.1)
    NEWS_CACHE.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps([{**a, "published_at": a["published_at"].isoformat()
                              if a.get("published_at") else None} for a in arts]))
    return arts


def bars_for_file(b: Built) -> list[Bar]:
    ms = b.move.move_start
    if b.negative:
        return [x for x in b.bars if ms - timedelta(minutes=NEG_BAR_PRE_MIN) <= x.ts
                <= ms + timedelta(minutes=NEG_BAR_POST_MIN)]
    lo = ms - timedelta(minutes=BAR_PRE_MIN)
    if G.session_of(ms) == "premarket":
        lo = min(lo, _at(b.day, 4))
    hi = min(max(_at(b.day, 16), ms + timedelta(minutes=90)), _at(b.day, 20))
    return [x for x in b.bars if lo <= x.ts <= hi]


def event_type_for(b: Built, knowable: list[NewsItem], post: list[NewsItem]) -> EventType:
    """Label precedence: earnings calendar / earnings headline → a specific Path B type →
    a specific headline type (relevance 1.0, −18 h … +2 h) → Path B macro/other →
    headline macro/other → NONE (no catalyst found anywhere)."""
    generic = {EventType.MACRO, EventType.OTHER, EventType.NONE}
    near = [n for n in knowable if n.relevance >= 1.0
            and n.published_at >= b.move.move_start - timedelta(hours=18)
            and n.origin == "golden" and n.sources and n.sources[0].verified] + \
           [n for n in post if n.relevance >= 1.0]
    if b.earnings or any(n.event_type == EventType.EARNINGS for n in near):
        return EventType.EARNINGS
    pb = b.seed.event_type if b.seed else None
    if pb is not None and pb not in generic:
        return pb
    for n in near:
        if n.event_type not in generic:
            return n.event_type
    if pb is not None and pb != EventType.OTHER:
        return pb
    if near:
        return next((n.event_type for n in near if n.event_type == EventType.MACRO),
                    EventType.OTHER)
    if pb is not None:
        return pb
    return EventType.NONE


def notes_for(b: Built, knowable_n: int) -> str:
    parts = [f"kind={b.move.kind}", f"interval={b.interval}",
             f"prev_close={b.prev_close:.4f}", f"anchor={b.move.anchor_price:.4f}",
             f"start={b.move.start_price:.4f}", f"cross={b.move.cross_ts:%H:%M}",
             f"retained={b.labels.retained}", f"trading_day={b.day.isoformat()}"]
    if b.seed:
        parts.append(f"path_b_dir={b.seed.direction}")
        parts.append(f"path_b_gap_pct={b.seed.gap_pct}")
        parts.append(f"path_b_outcome={b.seed.outcome}")
        if b.seed.one_liner:
            parts.append(f"path_b_catalyst_after_the_fact={b.seed.one_liner[:240]!r}")
    if knowable_n == 0:
        parts.append("no_headline_before_move")   # no headline naming the ticker in 24 h
    return "; ".join(parts)


def select(built: list[Built], target: int, cap: int, max_1min: int) -> list[Built]:
    """1-min cases first (≤ ``max_1min``), then earnings, then Path B seeds, then scan
    finds; within a tier the biggest moves first; at most ``cap`` cases per ticker."""
    def tier(b: Built) -> int:
        if b.interval == "1min":
            return 0
        if b.earnings:
            return 1
        return 2 if b.seed else 3
    per: Counter = Counter()
    n1 = 0
    out: list[Built] = []
    for b in sorted(built, key=lambda b: (tier(b), -b.labels.move_pct, b.ticker, b.day)):
        if len(out) >= target:
            break
        if per[b.ticker] >= cap or (tier(b) == 0 and n1 >= max_1min):
            continue
        per[b.ticker] += 1
        n1 += tier(b) == 0
        out.append(b)
    return out


def baseline_meta(b: Built) -> dict:
    if not b.prior_days:
        return {}
    if b.interval == "1min":
        try:
            from app.path_a.tape import build_tod_profile
            p = build_tod_profile(b.prior_days)
            return {"baseline_vol": {k: round(float(v), 1) for k, v in sorted(p.volume.items())},
                    "baseline_absret": {k: round(float(v), 4) for k, v in sorted(p.absret.items())},
                    "baseline_n_days": p.n_days}
        except ImportError:
            pass
    return {"baseline_vol": G.baseline_volume(b.prior_days), "baseline_n_days": len(b.prior_days)}


NEG_PROXIMITY_MIN = 180               # no negative within 3 h of any labelled ≥ 3 % move
NEG_SESSIONS = ((4, 0, 9, 30), (9, 30, 15, 30))   # first trigger per pre-market / session
NEG_BAR_PRE_MIN, NEG_BAR_POST_MIN = 60, 120


def find_negatives(t: str, series: dict[str, list[Bar]], closes: dict[date, float],
                   positives: list[Built], prev_tday, seeds_by, earn_days) -> list[Built]:
    """False breakouts on every day this ticker has 1-min (else 5-min) bars for — the
    same cached series, no extra Tradier load. 15-min bars can't show a 10-min trigger."""
    out: list[Built] = []
    pos_ts = [b.move.move_start for b in positives]
    by: dict[str, dict[date, list[Bar]]] = {}
    for iv in ("1min", "5min"):
        d_: dict[date, list[Bar]] = defaultdict(list)
        for x in series.get(iv) or []:
            d_[x.ts.date()].append(x)
        by[iv] = d_
    for d in sorted(set(by["1min"]) | set(by["5min"])):
        iv = next((i for i in ("1min", "5min") if covers(by[i].get(d, []), d)), None)
        pd_ = prev_tday(d)
        if iv is None or pd_ is None or pd_ not in closes:
            continue
        prior = [by[iv][k] for k in sorted(by[iv]) if k < d and covers(by[iv][k], k)][-BASELINE_DAYS:]
        base = G.baseline_volume(prior) if prior else None
        day_bars = by[iv][d]
        bars = [b for b in series[iv] if _at(pd_, 4) <= b.ts <= _at(d, 20)]
        for h0, m0, h1, m1 in NEG_SESSIONS:
            mv = G.find_false_breakout(day_bars, scan_from=_at(d, h0, m0), scan_to=_at(d, h1, m1),
                                       baseline_vol=base, interval_min=int(iv[:-3]))
            if mv is None or any(abs((mv.move_start - p).total_seconds()) < NEG_PROXIMITY_MIN * 60
                                 for p in pos_ts):
                continue
            try:
                lab = G.label_move(bars, mv, close_ts=_at(d, 16), interval_min=int(iv[:-3]))
            except ValueError:
                continue
            out.append(Built(ticker=t, day=d, interval=iv, move=mv, labels=lab,
                             prev_close=closes[pd_], bars=bars, seed=seeds_by.get((t, d)),
                             earnings=d in earn_days.get(t, set()), prior_days=prior,
                             negative=True))
    return out


def select_negatives(neg: list[Built], target: int, cap: int, max_1min: int) -> list[Built]:
    """Round-robin across tickers (each ticker's negatives oldest first), 1-min first,
    ≤ ``cap`` per ticker, ≤ ``max_1min`` 1-min cases."""
    queues: dict[str, list[Built]] = defaultdict(list)
    for b in sorted(neg, key=lambda b: (b.interval != "1min", b.move.move_start, b.ticker)):
        queues[b.ticker].append(b)
    out: list[Built] = []
    n1 = 0
    while len(out) < target and any(queues.values()):
        for t in sorted(queues):
            q = queues[t]
            while q and q[0].interval == "1min" and n1 >= max_1min:
                q.pop(0)
            if not q or sum(1 for b in out if b.ticker == t) >= cap:
                queues[t] = []
                continue
            b = q.pop(0)
            n1 += b.interval == "1min"
            out.append(b)
            if len(out) >= target:
                break
    return out


async def main(args) -> None:
    tb = TradierBars()
    print("· Path B seeds …", flush=True)
    seeds = await PB.fetch_seeds()
    seeds_by = {(s.ticker, s.session_date): s for s in seeds}
    simmer = [t for t in await PB.fetch_simmer_tickers() if t not in INDEXES]
    universe = sorted({s.ticker for s in seeds} | set(simmer)) if not args.tickers else args.tickers
    print(f"  {len(seeds)} seeds, {len(simmer)} Simmer tickers, universe {len(universe)}")

    hist_from = CASE_FROM - timedelta(days=40)
    qqq = await tb.daily("QQQ", hist_from, CASE_TO)
    tdays = [d.day for d in qqq]
    qqq_ret = {b.day: (b.close / a.close - 1) * 100 for a, b in zip(qqq, qqq[1:])}
    qqq_close = {d.day: d.close for d in qqq}

    def prev_tday(d: date) -> Optional[date]:
        earlier = [x for x in tdays if x < d]
        return earlier[-1] if earlier else None

    def next_tday(d: date) -> date:
        later = [x for x in tdays if x > d]
        return later[0] if later else d + timedelta(days=1)

    print("· earnings calendar …", flush=True)
    cal = await E.fetch_calendar(CASE_FROM - timedelta(days=3), CASE_TO)
    earn_days = E.reacting_days(cal, next_tday)

    print("· daily bars + candidates …", flush=True)
    daily: dict[str, list[DailyBar]] = {}
    cands: dict[str, set[date]] = {}
    skipped_illiquid = []
    for t in universe:
        dl = await tb.daily(t, hist_from, CASE_TO)
        if not dl:
            continue
        dv = statistics.median(x.close * x.volume for x in dl)
        if dv < MIN_DOLLAR_VOL:
            skipped_illiquid.append(t)
            continue
        daily[t] = dl
        days = candidate_days(dl, CASE_FROM, CASE_TO, G.THRESHOLD_PCT)
        days |= {s.session_date for s in seeds if s.ticker == t
                 and CASE_FROM <= s.session_date <= CASE_TO}
        if days:
            cands[t] = days
    print(f"  {sum(len(v) for v in cands.values())} candidate days on {len(cands)} tickers; "
          f"illiquid skipped: {len(skipped_illiquid)}")

    print("· intraday bars (prefetch, ≤ 2 req/s) …", flush=True)

    def needed(t: str) -> list[tuple[str, date, date]]:
        out = []
        for iv in INTERVALS:
            lo = INTERVAL_FROM[iv]
            hi = CASE_TO if iv != "15min" else min(CASE_TO, INTERVAL_FROM["5min"] + timedelta(days=1))
            if any(lo <= d <= hi for d in cands[t]):
                out.append((iv, lo, hi))
        return out

    sem = asyncio.Semaphore(4)

    async def prefetch(t: str, iv: str, lo: date, hi: date) -> None:
        async with sem:
            await tb.timesales_range(t, lo, hi, iv)

    await asyncio.gather(*(prefetch(t, iv, lo, hi) for t in sorted(cands)
                           for iv, lo, hi in needed(t)))
    print(f"  tradier requests so far {tb.requests}", flush=True)
    print("· labels …", flush=True)
    built: list[Built] = []
    neg_built: list[Built] = []
    no_move = 0
    for t in sorted(cands):
        days = sorted(cands[t])
        series: dict[str, list[Bar]] = {}
        for iv, lo, hi in needed(t):
            series[iv] = G.extended_hours_only(await tb.timesales_range(t, lo, hi, iv))
        closes = {d.day: d.close for d in daily[t]}
        for d in days:
            pd_ = prev_tday(d)
            if pd_ is None or pd_ not in closes:
                continue
            r = detect(t, d, pd_, closes[pd_], series)
            if r is None:
                no_move += 1
                continue
            iv, mv, lab, bars = r
            by_day: dict[date, list[Bar]] = defaultdict(list)
            for x in series[iv]:
                if x.ts.date() < mv.move_start.date():
                    by_day[x.ts.date()].append(x)
            prior = [by_day[k] for k in sorted(by_day) if covers(by_day[k], k)][-BASELINE_DAYS:]
            built.append(Built(ticker=t, day=d, interval=iv, move=mv, labels=lab,
                               prev_close=closes[pd_], bars=bars, seed=seeds_by.get((t, d)),
                               earnings=d in earn_days.get(t, set()), prior_days=prior))
        if not args.no_negatives:
            neg_built += find_negatives(t, series, closes, [b for b in built if b.ticker == t],
                                        prev_tday, seeds_by, earn_days)
    print(f"  {len(built)} moves labelled, {no_move} candidate days without a qualifying move; "
          f"tradier requests {tb.requests}")
    chosen = select(built, args.target, args.cap, args.max_1min)
    print(f"  selected {len(chosen)}: " + str(Counter(b.interval for b in chosen)))
    neg_chosen = select_negatives(neg_built, len(chosen), args.cap, args.max_1min) \
        if not args.no_negatives else []
    print(f"  {len(neg_built)} false breakouts found; selected {len(neg_chosen)}: "
          + str(Counter(b.interval for b in neg_chosen)))
    if args.dry:
        for b in chosen[:40]:
            print(f"   {b.ticker:5} {b.move.move_start:%Y-%m-%d %H:%M} {b.interval:5} "
                  f"{b.move.direction:4} {b.labels.move_pct:5.1f}% {b.labels.character:9} "
                  f"pk={b.labels.peak_min} gb={b.labels.giveback_pct} {b.labels.fwd_ret_pct}")
        return

    print("· quotes (company names) + headlines …", flush=True)
    aliases: dict[str, list[str]] = {}
    tick = sorted({b.ticker for b in chosen + neg_chosen})
    for i in range(0, len(tick), 50):
        q = await tb._get("quotes", {"symbols": ",".join(tick[i:i + 50])})
        for row in G_as_list(((q.get("quotes") or {}).get("quote"))):
            aliases[str(row.get("symbol")).upper()] = N.company_aliases(str(row.get("description") or ""))
    qqq_series = {iv: G.extended_hours_only(
        await tb.timesales_range("QQQ", INTERVAL_FROM[iv], CASE_TO, iv)) for iv in INTERVALS}

    def regime_for(b: Built):
        """QQQ vs its last regular close before move_start (no look-ahead), on the
        finest QQQ series that has a completed bar since that close."""
        ms = b.move.move_start
        close_day = ms.date() if ms.time() >= G.REGULAR_CLOSE and ms.date() in qqq_close \
            else prev_tday(ms.date())
        if close_day is None or close_day not in qqq_close:
            return None
        for iv in INTERVALS:
            qb = [x for x in qqq_series[iv] if _at(close_day, 4) <= x.ts < ms]
            if qb:
                return G.regime_at(qb, qqq_close[close_day], _at(close_day, 16), ms,
                                   interval_min=int(iv[:-3]))
        return None

    hf = N.HeadlineFetcher()
    bars_dir = Path(args.out).parent / "bars"

    async def make_case(b: Built) -> GoldenCase:
        ms = b.move.move_start
        arts = await cached_news(hf, b.ticker, ms - timedelta(hours=KNOWABLE_LOOKBACK_H),
                                 ms + timedelta(hours=POST_WINDOW_H))
        items = N.articles_to_items(b.ticker, arts, aliases.get(b.ticker, []))
        knowable = pick_knowable(G.knowable_before(items, ms))
        if b.seed:
            pbi = PB.catalyst_item(b.seed)
            if pbi is not None and pbi.published_at < ms:
                knowable.append(pbi)
        post = [n for n in items if n.published_at >= ms]
        et = event_type_for(b, knowable, post)
        cid = G.make_case_id(b.ticker, ms, negative=b.negative)
        named = sum(1 for n in knowable if n.origin == "golden"
                    and n.relevance >= N.RELEVANCE_NAMED)
        notes = notes_for(b, named) + "; regime_close=" + \
            str(G.regime_from_return(qqq_ret.get(b.day)))
        if b.negative:
            f30 = b.labels.fwd_ret_pct.get("30m")
            sign = 1 if b.move.direction == "up" else -1
            notes = (f"negative; trigger_dir={b.move.direction}; "
                     f"reversed_by_30m={f30 is not None and sign * f30 < 0}; " + notes)
            source = "negative"
            direction = G.actual_direction(b.labels.fwd_ret_pct)
        else:
            source = "earnings" if b.earnings else ("path_b" if b.seed else "scan")
            direction = b.move.direction
        case = GoldenCase(
            case_id=cid, ticker=b.ticker, move_start=ms, session=G.session_of(ms),
            direction=direction, move_pct=b.labels.move_pct, knowable=knowable,
            fwd_ret_pct=b.labels.fwd_ret_pct, peak_min=b.labels.peak_min,
            giveback_pct=b.labels.giveback_pct, character=b.labels.character,
            event_type=et, regime=regime_for(b), source=source, notes=notes)
        meta = {"prev_close": round(b.prev_close, 4),
                "anchor_price": round(b.move.anchor_price, 4),
                "start_price": round(b.move.start_price, 4),
                "move_start": ms.isoformat(), "cross_ts": b.move.cross_ts.isoformat(),
                "kind": b.move.kind, "negative": b.negative, **baseline_meta(b)}
        G.save_bar_file(cid, b.ticker, bars_for_file(b), b.interval, meta, bars_dir=bars_dir)
        return case

    cases: list[GoldenCase] = []
    neg_cases: list[GoldenCase] = []
    try:
        for b in chosen:
            cases.append(await make_case(b))
        for b in neg_chosen:
            neg_cases.append(await make_case(b))
    finally:
        await hf.close()
    n = G.save_cases(cases, args.out)
    neg_out = Path(args.out).with_name(Path(args.out).stem + "_neg.jsonl")
    n_neg = G.save_cases(neg_cases, neg_out) if not args.no_negatives else 0
    keep = {c.case_id for c in cases + neg_cases}
    for p in [*bars_dir.glob("*.json"), *bars_dir.glob("*.json.gz")]:
        cid = p.name.removesuffix(".gz").removesuffix(".json")
        if cid not in keep and (not args.no_negatives or not cid.endswith("-N")):
            p.unlink()                 # bar files of cases no longer selected
    print(f"· wrote {n} cases → {args.out}, {n_neg} negatives → {neg_out}; "
          f"news requests {hf.requests}; tradier requests {tb.requests}")
    for label, cs in (("positives", cases), ("negatives", neg_cases)):
        if not cs:
            continue
        print(f"  [{label}]")
        print("  by source", Counter(c.source for c in cs))
        print("  by event", Counter(c.event_type.value for c in cs))
        print("  by character", Counter(c.character for c in cs))
        print("  by direction", Counter(c.direction for c in cs))
        print("  by session", Counter(c.session for c in cs))
        print("  by regime", Counter(c.regime for c in cs))
        print("  no headline naming the ticker before the move",
              sum(1 for c in cs if "no_headline_before_move" in c.notes),
              "| event NONE", sum(1 for c in cs if c.event_type == EventType.NONE),
              "| empty knowable", sum(1 for c in cs if not c.knowable))
        print("  by interval", Counter(c.notes.split("interval=")[1].split(";")[0] for c in cs))
    if neg_cases:
        print("  negatives reversed by +30m",
              sum(1 for c in neg_cases if "reversed_by_30m=True" in c.notes))


def G_as_list(x):
    if x is None:
        return []
    return [x] if isinstance(x, dict) else list(x)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(G.GOLDEN_V1))
    ap.add_argument("--target", type=int, default=160)
    ap.add_argument("--cap", type=int, default=5, help="max cases per ticker")
    ap.add_argument("--max-1min", type=int, default=70, help="max 1-min cases")
    ap.add_argument("--tickers", nargs="*", default=None)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--no-negatives", action="store_true", help="skip the negative set")
    asyncio.run(main(ap.parse_args()))
