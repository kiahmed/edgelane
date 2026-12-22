"""Replay real days through Path A2's listen pipeline on a simulated clock (dev tool).

    .venv/bin/python tools/path_a_replay.py --data <dir> --out <dir>/REPORT.md \\
        [--cases jun02,jun03,jun04,jun05,jun06,dec14,dec17] [--max-usd 0.30] \\
        [--max-calls 150] [--why assume|off] [--scripted]

Real parts, as the engine runs them: ListenService, Router, MarketDesk, TickerAnalyst
(the gate, the off-hours hold), Grader, TapePoller, OptionsWatch, the Tradier budget,
TieredLLM (the LIVE OpenRouter free/paid tiers with the keys in edgelane_market.config;
Gemini extract only as the desk's fallback). What is replayed:

- Elon Musk's X posts of the day (X archive JSON: created_at / id / text /
  referenced_tweets) — pushed ~4 s after posting, as the filtered stream does;
- the recorded 1-min bars (Alpaca SIP JSON or Tradier timesales JSON) served as
  Tradier ``markets/timesales`` up to the simulated minute (finished bars only).

Not replayed: options (no history — every options step is "no option snapshot",
neutral, so only ``stock_only`` can fire; a delta-0.5 premium estimate is printed,
labelled as an estimate), Trump's Truth Social posts (not readable), other X
accounts. The grounded "why" search for tape surges is OFF by default: ``--why
assume`` answers every tape surge with "a reason was found" (no LLM, no cost), so
the gate's own false-fire rate on no-news moves is measured (an upper bound);
``--why off`` drops them ("not searched").

LLM spend is capped (``--max-usd`` over all cases; calls over ``--max-calls`` are
refused). Keys are read in code and never printed. ``--scripted`` uses no network
(a keyword model) — for a dry run of the harness itself.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sys
import time as _time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from app.path_a import research  # noqa: E402
from app.path_a.contracts import Bar  # noqa: E402
from app.path_a.listen.analyst import AnalystDeps, DailyBudget, TickerAnalyst  # noqa: E402
from app.path_a.listen.budget import BudgetedClient, TradierBudget  # noqa: E402
from app.path_a.listen.desk import DeskDeps, MarketDesk  # noqa: E402
from app.path_a.listen.grading import Grader  # noqa: E402
from app.path_a.listen.hours import MarketHours  # noqa: E402
from app.path_a.listen.listeners.tape import TapePoller, timesales_fetcher  # noqa: E402
from app.path_a.listen.llm import TieredLLM  # noqa: E402
from app.path_a.listen.market import OptionsWatch  # noqa: E402
from app.path_a.listen.models import RawItem, SourceRow, Step, Verdict, item_row  # noqa: E402
from app.path_a.listen.names import CompanyNames, tradier_fetch  # noqa: E402
from app.path_a.listen.ports import WhyResult  # noqa: E402
from app.path_a.listen.router import Router  # noqa: E402
from app.path_a.listen.service import ListenService, Parts, symbol_checker  # noqa: E402
from app.path_a.listen.settings import DEFAULTS, LLMSettings  # noqa: E402
from tests.path_a.listen.sim import ET, SimClock  # noqa: E402

UTC = timezone.utc
PUSH_DELAY_S = 4.0


# ------------------------------------------------------------------ cases --

@dataclass
class Case:
    key: str
    day: date
    title: str
    posts: list[str]                       # X archive files (Elon)
    bars: list[str]                        # Alpaca or Tradier bar files
    watch: list[str]                       # watchlist tickers
    start: datetime                        # sim start (ET)
    end: datetime                          # sim end (ET)
    descriptions: dict[str, str] = field(default_factory=dict)
    question: str = ""


def _et(d: date, h: int, m: int = 0) -> datetime:
    return datetime.combine(d, time(h, m), tzinfo=ET)


DESC = {"TSLA": "Tesla Inc", "NVDA": "NVIDIA Corp", "QQQ": "Invesco QQQ Trust",
        "SPY": "SPDR S&P 500 ETF Trust", "RIVN": "Rivian Automotive Inc",
        "SPCX": "Space Exploration Technologies Corp"}
ETF_KIND = {"QQQ", "SPY"}

JUNE = "alpaca_2025-05-30_06-06.json"


def cases() -> dict[str, Case]:
    out = {}
    for d in (2, 3, 4, 6):
        day = date(2025, 6, d)
        out[f"jun0{d}"] = Case(f"jun0{d}", day, f"{day:%a %b %d %Y} — quiet day (control)",
                               [f"elon_{day.isoformat()}.json"], [JUNE],
                               ["TSLA", "NVDA"], _et(day, 4), _et(day, 16, 30))
    day = date(2025, 6, 5)
    out["jun05"] = Case("jun05", day, "Thu Jun 05 2025 — the Musk–Trump feud",
                        ["elon_2025-06-05.json"], [JUNE, "alpaca_2025-06-04_05.json"],
                        ["TSLA", "NVDA"], _et(day, 4), _et(day, 16, 45),
                        question="Would the system have been short TSLA by ~12:50 ET?")
    day = date(2026, 12, 14)
    out["dec14"] = Case("dec14", day, "Mon Dec 14 2026 — TSLA +5 % at the open (broad rally)",
                        ["elon_pre_1214.json", "elon_2026-12-14.json"],
                        ["TSLA_2026-12-14.json", "QQQ_2026-12-14.json"], ["TSLA"],
                        _et(date(2026, 12, 13), 11), _et(day, 16, 30))
    day = date(2026, 12, 17)
    out["dec17"] = Case("dec17", day, "Thu Dec 17 2026 — SPCX +2.5 % (rally-driven)",
                        ["elon_pre_1217.json", "elon_2026-12-17.json"],
                        ["SPCX_2026-12-17.json", "QQQ_2026-12-17.json"], ["SPCX", "TSLA"],
                        _et(date(2026, 12, 16), 19), _et(day, 16, 30))
    return out


# ------------------------------------------------------------------ data --

def load_bars(paths: list[Path]) -> dict[str, list[Bar]]:
    out: dict[str, dict[datetime, Bar]] = {}
    for p in paths:
        raw = json.loads(p.read_text())
        if isinstance(raw, dict):                                   # Alpaca {sym: [...]}
            for sym, rows in raw.items():
                for r in rows:
                    ts = datetime.fromisoformat(r["t"].replace("Z", "+00:00")).astimezone(ET)
                    out.setdefault(sym, {})[ts] = Bar(ts=ts, open=r["o"], high=r["h"],
                                                      low=r["l"], close=r["c"],
                                                      volume=int(r["v"]))
        else:                                                       # Tradier timesales
            sym = p.name.split("_", 1)[0].upper()
            for r in raw:
                ts = datetime.fromisoformat(r["time"]).replace(tzinfo=ET)
                out.setdefault(sym, {})[ts] = Bar(ts=ts, open=r["open"], high=r["high"],
                                                  low=r["low"], close=r["close"],
                                                  volume=int(r.get("volume") or 0))
    return {s: [m[k] for k in sorted(m)] for s, m in out.items()}


def load_posts(paths: list[Path]) -> list[dict]:
    out = []
    for p in paths:
        for r in json.loads(p.read_text()):
            at = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
            refs = [x.get("type") for x in r.get("referenced_tweets") or []]
            out.append({"id": r["id"], "at": at, "text": r.get("text") or "",
                        "reply": "replied_to" in refs or r.get("text", "").startswith("@"),
                        "quote": "quoted" in refs})
    return sorted(out, key=lambda x: x["at"])


class ReplayTradier:
    """Recorded bars as Tradier: timesales up to the simulated minute (finished bars
    only), quotes from the last finished bar, no options history."""

    def __init__(self, clock: SimClock, bars: dict[str, list[Bar]]):
        self.clock, self.b = clock, bars
        self.calls: dict[str, int] = {}

    def _n(self, k: str) -> None:
        self.calls[k] = self.calls.get(k, 0) + 1

    def _done(self, sym: str, day: Optional[date] = None) -> list[Bar]:
        now = self.clock()
        out = [x for x in self.b.get(sym, ()) if x.ts + timedelta(minutes=1) <= now]
        if day is not None:
            out = [x for x in out if x.ts.astimezone(ET).date() == day]
        return out

    async def _get(self, path: str, params: Optional[dict] = None) -> dict:
        self._n(path)
        if path != "markets/timesales":
            return {}
        sym = str((params or {}).get("symbol") or "").upper()
        day = date.fromisoformat(str((params or {}).get("start"))[:10])
        rows = [{"time": x.ts.astimezone(ET).replace(tzinfo=None).isoformat(), "open": x.open,
                 "high": x.high, "low": x.low, "close": x.close, "volume": x.volume}
                for x in self._done(sym, day)]
        return {"series": {"data": rows} if rows else None}

    async def stock_quotes(self, symbols: list[str]) -> dict:
        self._n("quotes")
        out = {}
        for s in symbols:
            s = str(s).upper()
            if s not in self.b:
                continue
            done = self._done(s)
            last = done[-1].close if done else self.b[s][0].open
            out[s] = {"symbol": s, "last": last, "type": "etf" if s in ETF_KIND else "stock",
                      "description": DESC.get(s, s)}
        return out

    async def option_expirations(self, symbol: str) -> list[str]:
        self._n("expirations")
        return []                                   # no options history → neutral

    async def options_chain(self, symbol: str, expiration: str, greeks: bool = False):
        self._n("chain")
        return []

    async def market_calendar(self, month: int, year: int) -> dict:
        raise RuntimeError("replay: weekday fallback")


# ------------------------------------------------------------------ LLM --

class Spend:
    def __init__(self, max_usd: float, max_calls: int):
        self.max_usd, self.max_calls = max_usd, max_calls
        self.usd = 0.0
        self.calls = 0
        self.refused = 0
        self.rows: list[dict] = []

    def ok(self) -> bool:
        return self.usd < self.max_usd and self.calls < self.max_calls


class ScriptedModel:
    """--scripted: no network; keyword answers (a harness dry run only)."""

    async def __call__(self, url, headers, body, timeout):
        user = body["messages"][1]["content"]
        desk = body["messages"][0]["content"].startswith("You are a market desk")
        hot = any(w in user.lower() for w in ("never shown", "without me", "trump", "bill"))
        if desk:
            out = {"relevant": hot, "market_wide": False, "market_direction": "none",
                   "materiality": 0.8 if hot else 0.1, "gist": "scripted",
                   "sectors": [], "tickers": [{"ticker": "TSLA", "direction": "down",
                                               "confidence": 0.8, "why": "feud"}] if hot else [],
                   "repeat_of_earlier": False}
        else:
            out = {"relevant": True, "is_new": True, "direction": "down" if hot else "none",
                   "sentiment": -0.8 if hot else 0.0, "materiality": 0.8 if hot else 0.1,
                   "gist": "scripted", "event_type": "other", "confidence": 0.5}
        return httpx.Response(200, json={"model": body["models"][0], "choices": [
            {"message": {"content": json.dumps(out)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0}})


def counted_post(clock: SimClock, spend: Spend, scripted: bool):
    inner = ScriptedModel() if scripted else research._default_post

    async def post(url, headers, body, timeout):
        if not spend.ok():
            spend.refused += 1
            return httpx.Response(402, json={"error": {"code": 402,
                                                       "message": "replay spend cap"}})
        spend.calls += 1
        clock.busy += 1
        try:
            r = await inner(url, headers, body, timeout)
        finally:
            clock.busy -= 1
        try:
            spend.usd += float(((r.json() or {}).get("usage") or {}).get("cost") or 0.0)
        except Exception:                                        # noqa: BLE001
            pass
        return r
    return post


class NoSearchGemini:
    """Gemini extract only (the desk's fallback); grounded search refused."""

    def __init__(self, real: Any, clock: SimClock, spend: Spend):
        self.real, self.clock, self.spend = real, clock, spend
        self.model = getattr(real, "model", "gemini")
        self.search_usd = getattr(real, "search_usd", 0.0)

    async def grounded(self, prompt):
        raise research.BackendError("config", "grounded search off in the replay")

    async def extract(self, prompt, schema):
        if not self.spend.ok():
            self.spend.refused += 1
            raise research.BackendError("config", "replay spend cap")
        self.spend.calls += 1
        self.clock.busy += 1
        try:
            ex = await self.real.extract(prompt, schema)
        finally:
            self.clock.busy -= 1
        self.spend.usd += research.call_cost_usd(self.model, ex.tokens or {})
        return ex


class ReplayLLM:
    """TieredLLM for judge / verdict / desk; ``why`` per ``--why``."""

    def __init__(self, llm: TieredLLM, why_mode: str):
        self.llm, self.why_mode = llm, why_mode
        self.whys = 0

    def __getattr__(self, name):
        return getattr(self.llm, name)

    async def why(self, ticker, company, move_desc, since, now):
        self.whys += 1
        if self.why_mode == "assume":
            m = re.search(r"([+-]\d+(?:\.\d+)?)%", move_desc or "")
            d = "up" if m and float(m.group(1)) > 0 else "down"
            v = Verdict(relevant=True, is_new=True, direction=d, sentiment=0.7 if d == "up" else -0.7,
                        materiality=0.7, gist="(replay) a reason assumed found", tier="fake")
            return WhyResult(v, Step("verdict", True, "why: assumed (replay)", now,
                                     data={"kind": "why", "assumed": True}), [])
        return WhyResult(None, Step("verdict", False, "search off in the replay", now), [])


# ------------------------------------------------------------------ world --

class MemStore:
    def __init__(self, sources):
        self._sources = list(sources)
        self.rows: dict[str, dict] = {}

    async def save_item(self, f) -> bool:
        self.rows[f.id] = item_row(f)
        return True

    async def has_item(self, fid) -> bool:
        return False

    async def items(self, *, ticker=None, day=None, since_day=None, limit=200):
        return [r for r in self.rows.values() if ticker is None or r["ticker"] == ticker]

    async def sources(self, *, enabled_only=False, ticker=None):
        return list(self._sources)

    async def upsert_auto_sources(self, rows):
        return 0


class Pub:
    def __init__(self):
        self.msgs: list[dict] = []

    async def publish(self, m):
        self.msgs.append(m)
        return True, "would publish (replay)"

    def health(self):
        return {"state": "replay", "published": len(self.msgs)}


class ReplayX:
    def __init__(self, clock: SimClock, posts: list[dict], start: datetime):
        self.clock = clock
        self.posts = [p for p in posts if p["at"] >= start.astimezone(UTC) - timedelta(minutes=10)]
        self.heard = 0

    def set_targets(self, t):
        pass

    def health(self):
        return {"state": "up", "heard": self.heard}

    async def run(self, emit):
        for p in self.posts:
            due = p["at"] + timedelta(seconds=PUSH_DELAY_S)
            wait = (due - self.clock()).total_seconds()
            if wait > 0:
                await self.clock.sleep(wait)
            self.heard += 1
            text = p["text"]
            await emit(RawItem(platform="x", item_key=p["id"], headline=text[:200], text=text,
                               heard_at=self.clock(), published_at=p["at"], author="elonmusk",
                               url=f"https://x.com/elonmusk/status/{p['id']}",
                               meta={"is_reply": p["reply"], "is_quote": p["quote"]}))
        while True:
            await self.clock.sleep(3600)


async def run_case(c: Case, data: Path, spend: Spend, args, app_settings) -> dict:
    clock = SimClock(c.start)
    bars = load_bars([data / f for f in c.bars])
    posts = load_posts([data / f for f in c.posts])
    tradier = ReplayTradier(clock, bars)
    cap = min(args.max_usd, max(0.0, args.max_usd - spend.usd))
    s = replace(DEFAULTS, enabled=True,
                listeners={"benzinga": False, "x": True, "edgar": False, "wires": False,
                           "tape": True, "options_flow": False},
                llm=replace(LLMSettings(), daily_cap_usd=max(0.01, cap)))
    budget = TradierBudget(lambda: s.tradier_calls_per_min, monotonic=clock.mono,
                           sleep=clock.sleep, rate_state=lambda: {})
    client = BudgetedClient(tradier, budget)
    hours = MarketHours()
    box: dict[str, Any] = {}
    tape = TapePoller(timesales_fetcher(client), settings=lambda: s, clock=clock,
                      sleep=clock.sleep, monotonic=clock.mono)
    options = OptionsWatch(client, settings=lambda: s, clock=clock, sleep=clock.sleep,
                           monotonic=clock.mono, is_regular=hours.is_regular)
    gemini = None
    if not args.scripted:
        try:
            gemini = NoSearchGemini(research.make_backend("gemini", app_settings), clock, spend)
        except research.BackendError:
            gemini = None
    llm_rows: list[dict] = []

    async def record(row: dict) -> None:
        llm_rows.append(dict(row))
    key = "scripted" if args.scripted else str(getattr(app_settings, "openrouter_api_key", "") or "")
    tiered = TieredLLM(settings=lambda: s, openrouter_key=key, gemini=gemini,
                       post=counted_post(clock, spend, args.scripted), record=record,
                       fetch_time=None, clock=clock)
    llm = ReplayLLM(tiered, args.why)
    store = MemStore([SourceRow("*", "x", "elonmusk"), SourceRow("TSLA", "x", "elonmusk")])
    grader = Grader(tape, store, settings=lambda: s, clock=clock, sleep=clock.sleep)
    deps = AnalystDeps(settings=lambda: s, llm=llm, tape=tape, options=options, store=store,
                       clock=clock, sleep=clock.sleep, grader=grader,
                       is_regular=hours.is_regular, in_session=hours.in_session,
                       next_open=hours.next_open, flow_whys=DailyBudget(lambda: 0))
    pub = Pub()

    async def ensure(t):
        return await box["svc"].ensure_analyst(t)
    desk = MarketDesk(DeskDeps(settings=lambda: s, llm=llm, store=store,
                               analyst_for=lambda t: box["svc"].analyst_for(t),
                               ensure_analyst=ensure, verify_symbols=symbol_checker(client),
                               global_handles=lambda: box["svc"].targets.global_handles,
                               publisher=pub, clock=clock))
    xs = ReplayX(clock, posts, c.start)
    parts = Parts(router=Router(), listeners={"x": xs, "tape": tape},
                  make_analyst=lambda t, co: TickerAnalyst(t, co, deps), llm=tiered,
                  background={"options": options.run}, target_sinks=[options],
                  stoppers=[grader.stop], desk=desk, publisher=pub, budget=budget, hours=hours)

    async def select_many(table, select="*", filters=None, **kw):
        return [{"symbol": t, "active": True, "source": "user"} for t in c.watch]

    async def load():
        return s, [], "db"
    svc = ListenService(parts=parts, store=store, may_act=lambda: True, select_many=select_many,
                        load_settings=load, names=CompanyNames(tradier_fetch(client)),
                        clock=clock, sleep=clock.sleep, monotonic=clock.mono)
    box["svc"] = svc
    t0 = _time.monotonic()
    task = asyncio.create_task(svc.run())
    await clock.run_until(c.end)
    # let graders finish the last follow-ups
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    wall = _time.monotonic() - t0
    return summarize_case(c, svc, desk, xs, posts, llm_rows, pub, bars, llm, wall, tradier)


# ------------------------------------------------------------------ report --

IV = {"TSLA": 0.65, "NVDA": 0.5, "RIVN": 0.7, "SPCX": 0.8, "QQQ": 0.2, "SPY": 0.17}


def est_option(ticker: str, px: float, move_pct: float, dte: float = 3.0) -> dict:
    """A delta-0.5 weekly at-the-money estimate — an ESTIMATE, not a quote: premium
    ≈ 0.4 · S · IV · √(T); P&L ≈ 0.5 · |ΔS| (gamma/theta ignored)."""
    iv = IV.get(ticker, 0.5)
    prem = 0.4 * px * iv * math.sqrt(dte / 365.0)
    gain = 0.5 * abs(move_pct) / 100.0 * px
    return {"premium": round(prem, 2), "gain_pct": round(gain / prem * 100.0, 0) if prem else None}


def _t(iso: Optional[str]) -> str:
    if not iso:
        return "–"
    return datetime.fromisoformat(iso).astimezone(ET).strftime("%H:%M:%S")


def summarize_case(c: Case, svc, desk, xs, posts, llm_rows, pub, bars, llm, wall, tradier) -> dict:
    day_posts = [p for p in posts if p["at"].astimezone(ET).date() == c.day
                 or p["at"] >= c.start.astimezone(UTC)]
    desk_items = list(desk.items)
    desk_pass = [f for f in desk_items if f.step("filter") and f.step("filter").ok]
    fires, repeats, tape = [], 0, []
    analyst_rows = []
    for t, a in sorted(svc.analysts.items()):
        for f in a.items:
            r = item_row(f)
            analyst_rows.append(r)
            if f.item.platform == "tape":
                tape.append(r)
            dec = f.step("decision")
            if f.outcome == "repeat" and dec is not None and dec.data.get("same_move_of"):
                repeats += 1
            if f.outcome != "would_trade" or dec is None:
                continue
            g = f.grading or {}
            fav = (g.get("fav_pct") or {}).get("20")
            adv = (g.get("adv_pct") or {}).get("20")
            fav10 = (g.get("fav_pct") or {}).get("10")
            true = fav is not None and adv is not None and fav >= 1.0 and fav > adv
            px = g.get("px0") or 0.0
            fires.append({
                "ticker": t, "tier": dec.data.get("tier"), "direction": f.direction,
                "platform": f.item.platform, "heard": _t(r["heard_at"]),
                "decided": dec.at.astimezone(ET).strftime("%H:%M:%S"),
                "confirm_s": dec.data.get("confirm_s"),
                "item": (f.item.headline or "")[:90].replace("\n", " ").replace("|", "/"),
                "gist": ((f.verdict.gist if f.verdict else "") or "")[:80].replace("|", "/"),
                "fav10": fav10, "fav20": fav, "adv20": adv, "true": true,
                "no_news": f.item.platform == "tape",
                "est": est_option(t, px, fav or 0.0) if px else None})
    stages: dict[str, int] = {}
    cost = 0.0
    errs = 0
    for r in llm_rows:
        stages[r.get("stage", "?")] = stages.get(r.get("stage", "?"), 0) + 1
        cost += float(r.get("cost_usd") or r.get("cost") or 0.0)
        errs += 1 if r.get("error") else 0
    by_out: dict[str, int] = {}
    for r in analyst_rows:
        k = f"{r['platform']}:{r['outcome']}"
        by_out[k] = by_out.get(k, 0) + 1
    tsla = bars.get("TSLA") or bars.get(c.watch[0]) or []
    day_bars = [b for b in tsla if b.ts.astimezone(ET).date() == c.day]
    reg = [b for b in day_bars if time(9, 30) <= b.ts.astimezone(ET).time() < time(16, 0)]
    move = None
    if reg:
        prior = [b for b in tsla if b.ts.astimezone(ET).date() < c.day
                 and b.ts.astimezone(ET).time() < time(16, 0)]
        ref = prior[-1].close if prior else reg[0].open
        move = {"ref": ref, "close": reg[-1].close, "pct": round((reg[-1].close / ref - 1) * 100, 2),
                "low_pct": round((min(b.low for b in reg) / ref - 1) * 100, 2),
                "high_pct": round((max(b.high for b in reg) / ref - 1) * 100, 2)}
    return {"case": c, "posts": len(day_posts), "heard": xs.heard,
            "desk_items": len(desk_items), "desk_pass": len(desk_pass),
            "desk": [(f.item.headline[:80].replace("\n", " ").replace("|", "/"), f.outcome,
                      (f.steps[-1].reason if f.steps else "")[:110].replace("|", "/"),
                      _t(item_row(f)["heard_at"])) for f in desk_items
                     if f.step("filter") and f.step("filter").ok],
            "llm_calls": len(llm_rows), "llm_stages": stages, "llm_cost": round(cost, 4),
            "llm_errors": errs, "whys": llm.whys, "fires": fires, "same_move": repeats,
            "tape_items": len(tape), "outcomes": by_out, "published": len(pub.msgs),
            "move": move, "wall_s": round(wall, 1), "tradier": dict(tradier.calls),
            "held": [item_row(f) for a in svc.analysts.values() for f in a.items
                     if (f.step("stock") and (f.step("stock").data or {}).get("held_from"))]}


def write_report(results: list[dict], spend: Spend, args, out: Path) -> None:
    L: list[str] = []
    w = L.append
    w("# Path A2 replay — real days through the listen pipeline\n")
    w(f"Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC by `tools/path_a_replay.py` "
      f"(why = `{args.why}`, {'scripted model' if args.scripted else 'LIVE OpenRouter'}).\n")
    w("Real pipeline parts on a simulated clock; Elon's real X posts pushed ~4 s after "
      "posting; real 1-min bars (finished bars only). **No options history** — every "
      "options step is neutral, so only `stock_only` can fire; option P&L below is a "
      "**delta-0.5 estimate** (premium ≈ 0.4·S·IV·√T, 3 DTE), not a quote. Trump's "
      "Truth Social posts are not in the data (unreadable). With `why = assume`, every "
      "tape surge is treated as if a reason were found — the gate's no-news false "
      "fires are an upper bound.\n")
    w(f"LLM: {spend.calls} live calls, ≈ ${spend.usd:.4f} (OpenRouter-reported + Gemini estimate)"
      f"{f', {spend.refused} refused by the cap' if spend.refused else ''}.\n")
    w("## Per day\n")
    w("| day | posts | past filter (desk) | LLM calls | would_trade | true | false | "
      "no-news fires (tape) | same-move linked | TSLA/main day move |")
    w("|---|---|---|---|---|---|---|---|---|---|")
    for r in results:
        c = r["case"]
        f = r["fires"]
        tf = sum(1 for x in f if x["true"])
        nn = sum(1 for x in f if x["no_news"])
        mv = r["move"]
        mvs = (f"{mv['pct']:+.2f}% (low {mv['low_pct']:+.2f}%, high {mv['high_pct']:+.2f}%)"
               if mv else "–")
        w(f"| {c.key} | {r['posts']} | {r['desk_pass']} | {r['llm_calls']} | {len(f)} | {tf} | "
          f"{len(f) - tf} | {nn} | {r['same_move']} | {mvs} |")
    w("")
    for r in results:
        c = r["case"]
        w(f"## {c.title}\n")
        if c.question:
            w(f"**{c.question}**\n")
            ans = [x for x in r["fires"] if x["ticker"] == "TSLA" and x["direction"] == "down"
                   and x["decided"] <= "12:50:59"]
            if ans:
                x = ans[0]
                w(f"→ **Yes** — short (long put, tier `{x['tier']}`) decided {x['decided']} ET on "
                  f"“{x['item']}”.\n")
            else:
                later = [x for x in r["fires"] if x["ticker"] == "TSLA" and x["direction"] == "down"]
                w("→ **No**" + (f" — the first TSLA put came at {later[0]['decided']} ET"
                                 if later else " — no TSLA put fired that day") + ".\n")
        w(f"- posts in the window: {r['posts']}, heard: {r['heard']}; desk items {r['desk_items']}, "
          f"past its filter {r['desk_pass']}; would publish {r['published']}")
        w(f"- LLM: {r['llm_calls']} calls ({', '.join(f'{k} {v}' for k, v in sorted(r['llm_stages'].items()))}),"
          f" ${r['llm_cost']:.4f}, errors {r['llm_errors']}; tape surges asked 'why': {r['whys']}")
        w(f"- analyst outcomes: {', '.join(f'{k} {v}' for k, v in sorted(r['outcomes'].items()))}")
        w(f"- Tradier calls (simulated): {sum(r['tradier'].values())}; replay wall time {r['wall_s']} s")
        if r["held"]:
            w(f"- held for the open (pending_open): {len(r['held'])} item(s): "
              + "; ".join(f"{h['headline'][:50]} → {h['outcome']}" for h in r["held"]))
        if r["desk"]:
            w("\nDesk items past the filter:\n")
            w("| heard ET | post | outcome | why |")
            w("|---|---|---|---|")
            for h, o, why, at in r["desk"]:
                w(f"| {at} | {h} | {o} | {why} |")
        if r["fires"]:
            w("\nWould-trade fires:\n")
            w("| ticker | tier | dir | heard | decided | confirm s | on | fav +10 | fav +20 | adv +20 | verdict | est. option |")
            w("|---|---|---|---|---|---|---|---|---|---|---|---|")
            for x in r["fires"]:
                est = (f"~${x['est']['premium']} → {x['est']['gain_pct']:+.0f}%"
                       if x["est"] and x["est"]["gain_pct"] is not None else "–")
                w(f"| {x['ticker']} | {x['tier']} | {x['direction']} | {x['heard']} | {x['decided']} | "
                  f"{x['confirm_s']} | {x['platform']}: {x['item'][:50]} | {x['fav10']} | {x['fav20']} | "
                  f"{x['adv20']} | {'TRUE' if x['true'] else 'false'} | {est} |")
        else:
            w("\nNo would-trade fires.\n")
        w("")
    out.write_text("\n".join(L) + "\n")


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--cases", default="jun02,jun03,jun04,jun05,jun06,dec14,dec17")
    ap.add_argument("--max-usd", type=float, default=0.30)
    ap.add_argument("--max-calls", type=int, default=150)
    ap.add_argument("--why", choices=("assume", "off"), default="assume")
    ap.add_argument("--scripted", action="store_true")
    ap.add_argument("--json", type=Path, default=None)
    args = ap.parse_args()
    app_settings = None
    if not args.scripted:
        from app.config import load_settings
        app_settings = load_settings()
        if not getattr(app_settings, "openrouter_api_key", ""):
            print("no OPENROUTER_API_KEY in the config — use --scripted", file=sys.stderr)
            return 2
    spend = Spend(args.max_usd, args.max_calls)
    all_cases = cases()
    results = []
    for k in [x.strip() for x in args.cases.split(",") if x.strip()]:
        c = all_cases[k]
        print(f"[replay] {k}: {c.title}", flush=True)
        r = await run_case(c, args.data, spend, args, app_settings)
        print(f"[replay] {k}: {len(r['fires'])} fires, {r['llm_calls']} LLM calls, "
              f"spend so far ${spend.usd:.4f} ({spend.calls} calls)", flush=True)
        results.append(r)
    write_report(results, spend, args, args.out)
    if args.json:
        args.json.write_text(json.dumps([{k: v for k, v in r.items() if k != "case"} | {
            "case": r["case"].key} for r in results], default=str, indent=1))
    print(f"[replay] wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
