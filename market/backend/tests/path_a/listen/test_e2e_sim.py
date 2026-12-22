"""Path A2 end to end, on a simulated clock and market (owner, 2026-12-22).

Real parts: ListenService, Router, MarketDesk, TickerAnalyst, Grader, TieredLLM (its
prompts, parsing, tiers and cost ledger), TapePoller, OptionsWatch, the options-first
ear, the shared Tradier budget, MarketHours. Fakes only at the edges: the X stream
(scripted posts), OpenRouter's HTTP (a scripted "model" that reads the real
prompts), Gemini's grounded search, Tradier (``sim.SimTradier`` over a scripted
market), the store (memory) and the Pub/Sub publisher.

Scenario (a Wednesday, 2026-12-16):

- 12:40 Elon: "Tesla makes great cars" → weak everywhere (desk and TSLA).
- 13:00 Trump on X: a ban on Nvidia chip sales to China. The desk routes it to NVDA
  (watched), AMD (on demand) and the market/sector ETFs SPY, QQQ, SMH (on demand),
  and publishes it once. NVDA falls 4 % on 8× volume with puts bid → ``strong``;
  AMD −3 % with quiet options → ``stock_only``; the ETFs follow.
- 13:00:45 Walter Bloomberg reposts it → ``repeat``, not triaged twice, not published.
- 13:57 unusual TSLA call buying with no news, the stock breaks up at 14:00 →
  ``flow_lead``.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from app.path_a import research
from app.path_a.listen.analyst import AnalystDeps, DailyBudget, TickerAnalyst
from app.path_a.listen.budget import BudgetedClient, TradierBudget
from app.path_a.listen.desk import DeskDeps, MarketDesk
from app.path_a.listen.grading import Grader, summarize
from app.path_a.listen.hours import MarketHours
from app.path_a.listen.listeners.options_flow import OptionsFlowListener
from app.path_a.listen.listeners.tape import TapePoller, timesales_fetcher
from app.path_a.listen.llm import TieredLLM
from app.path_a.listen.market import OptionsWatch
from app.path_a.listen.models import RawItem, SourceRow, item_row
from app.path_a.listen.names import CompanyNames, tradier_fetch
from app.path_a.listen.router import Router
from app.path_a.listen.service import ListenService, Parts, symbol_checker
from app.path_a.listen.settings import DEFAULTS
from tests.path_a.listen.sim import ET, Flow, Move, SimClock, SimMarket, SimTradier, Ticker

DAY = date(2026, 12, 16)


def et(h, m=0, s=0) -> datetime:
    return datetime(2026, 12, 16, h, m, s, tzinfo=ET)


ON = replace(DEFAULTS, enabled=True,
             listeners={"benzinga": False, "x": True, "edgar": False, "wires": False,
                        "tape": True, "options_flow": True})

BAN = ("We will be banning ALL Nvidia chip sales to China, effective immediately. "
       "No more! America First!")
REPOST = "TRUMP: U.S. WILL BAN ALL NVIDIA CHIP SALES TO CHINA, EFFECTIVE IMMEDIATELY"
CARS = "Tesla makes great cars"

POSTS = [  # (heard ET, author, text, key)
    (et(12, 40, 3), "elonmusk", CARS, "x-cars"),
    (et(13, 0, 4), "realdonaldtrump", BAN, "x-ban"),
    (et(13, 0, 45), "deitaone", REPOST, "x-repost"),
]


# ------------------------------------------------------------------ edges --

class ScriptedX:
    """The X stream: emits each scripted post at its time (push, ~4 s after posting)."""

    def __init__(self, clock: SimClock, posts):
        self.clock, self.posts = clock, list(posts)
        self.targets = None
        self.sent: list[str] = []

    def set_targets(self, t):
        self.targets = t

    def health(self):
        return {"state": "up"}

    async def run(self, emit):
        for heard, author, text, key in self.posts:
            wait = (heard - self.clock()).total_seconds()
            if wait > 0:
                await self.clock.sleep(wait)
            if key in self.sent:
                continue
            self.sent.append(key)
            await emit(RawItem(platform="x", item_key=key, headline=text[:200], text=text,
                               heard_at=self.clock(), author=author,
                               published_at=heard.astimezone(timezone.utc) - timedelta(seconds=4),
                               url=f"https://x.com/{author}/status/{key}"))
        while True:
            await self.clock.sleep(3600)


def _verdict(relevant, new, direction, sentiment, materiality, gist, event="regulatory"):
    return {"relevant": relevant, "is_new": new, "direction": direction,
            "sentiment": sentiment, "materiality": materiality, "gist": gist,
            "event_type": event, "published_guess": None, "confidence": 0.8}


class ScriptedOpenRouter:
    """OpenRouter's HTTP: reads the REAL prompt, answers like a sober model would."""

    def __init__(self):
        self.calls: list[dict] = []

    async def __call__(self, url, headers, body, timeout):
        system = body["messages"][0]["content"]
        user = body["messages"][1]["content"]
        paid = not str(body["models"][0]).endswith(":free") and body["models"][0] != "openrouter/free"
        kind = ("desk" if system.startswith("You are a market desk") else
                "verdict" if "Item to judge:" in user else "judge")
        self.calls.append({"kind": kind, "paid": paid, "user": user})
        out = self.answer(kind, user)
        model = body["models"][0]
        cost = 0.0004 if paid else 0.0
        return httpx.Response(200, json={
            "model": model, "choices": [{"message": {"content": json.dumps(out)},
                                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 900, "completion_tokens": 80, "cost": cost}})

    @staticmethod
    def _ticker(user: str) -> str:
        return user.split("Stock: ", 1)[1].split(" ", 1)[0] if "Stock: " in user else "?"

    def answer(self, kind: str, user: str) -> dict:
        post = user.split("Post:", 1)[-1] if kind == "desk" else user.split("item", 1)[-1]
        if kind == "desk":
            if "great cars" in post:
                return {"relevant": False, "market_wide": False, "market_direction": "none",
                        "materiality": 0.05, "gist": "Musk praises Tesla cars",
                        "sectors": [], "tickers": [], "repeat_of_earlier": False}
            repeat = "ban" in post.lower() and "Earlier market-moving posts today:\n<<<DATA" in user
            return {"relevant": True, "market_wide": True, "market_direction": "down",
                    "materiality": 0.9, "gist": "Trump bans Nvidia chip sales to China",
                    "sectors": [{"name": "semiconductors", "direction": "down"}],
                    "tickers": [{"ticker": "NVDA", "direction": "down", "confidence": 0.95,
                                 "why": "direct export ban"},
                                {"ticker": "AMD", "direction": "down", "confidence": 0.8,
                                 "why": "same China exposure"}],
                    "repeat_of_earlier": repeat}
        t = self._ticker(user)
        if "great cars" in post:
            return _verdict(True, True, "up", 0.3, 0.1, "Musk praises Tesla's cars", "other")
        if "ban" in post.lower():
            hit = {"NVDA": 0.95, "AMD": 0.8, "SMH": 0.85, "QQQ": 0.7, "SPY": 0.65}.get(t, 0.5)
            return _verdict(True, True, "down", -0.9, hit,
                            f"US bans Nvidia chip sales to China; {t} hit")
        return _verdict(False, False, "none", 0.0, 0.0, "unrelated", "other")


def nothing_found() -> research.FakeBackend:
    return research.FakeBackend(payload={"nothing_found": True, "sources": []},
                                note="no news found", tokens={"in": 800, "out": 100},
                                searches=1, model="gemini-fake")


class MemStore:
    def __init__(self, sources):
        self._sources = list(sources)
        self.rows: dict[str, dict] = {}
        self.saves = 0

    async def save_item(self, f) -> bool:
        self.saves += 1
        self.rows[f.id] = item_row(f)
        return True

    async def has_item(self, fid) -> bool:
        return False                       # a fresh day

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
        return True, "published"

    def health(self):
        return {"state": "enabled", "published": len(self.msgs)}


# ------------------------------------------------------------------ world --

def market(clock: SimClock) -> SimMarket:
    ban = et(13, 0, 10)
    return SimMarket(clock, [
        Ticker("NVDA", 180.0, 220_000, description="NVIDIA Corp", strike_step=2.5,
               moves=[Move(ban, 3, -4.0, vol_x=8.0)],
               flows=[Flow(ban, ban + timedelta(minutes=8), "put", boost=0.5,
                           extra_per_min=4000)]),
        Ticker("AMD", 140.0, 90_000, description="Advanced Micro Devices Inc",
               strike_step=2.5, moves=[Move(ban + timedelta(seconds=50), 3, -3.0, vol_x=8.0)]),
        Ticker("SMH", 300.0, 25_000, kind="etf", description="VanEck Semiconductor ETF",
               strike_step=5.0, moves=[Move(ban + timedelta(seconds=40), 3, -2.5, vol_x=7.0)]),
        Ticker("QQQ", 520.0, 120_000, kind="etf", description="Invesco QQQ Trust",
               strike_step=5.0, moves=[Move(ban + timedelta(seconds=30), 4, -1.2, vol_x=4.0)]),
        Ticker("SPY", 600.0, 150_000, kind="etf", description="SPDR S&P 500 ETF Trust",
               strike_step=5.0, moves=[Move(ban + timedelta(seconds=30), 4, -0.8, vol_x=3.5)]),
        Ticker("TSLA", 350.0, 120_000, description="Tesla Inc", strike_step=5.0,
               moves=[Move(et(14, 0, 0), 3, 1.5, vol_x=6.0)],
               flows=[Flow(et(13, 57), et(14, 6), "call", boost=0.8, extra_per_min=2500)]),
    ], DAY)


async def build(settings=ON):
    clock = SimClock(et(12, 30))
    m = market(clock)
    tradier = SimTradier(m)
    budget = TradierBudget(lambda: s.tradier_calls_per_min, monotonic=clock.mono,
                           sleep=clock.sleep, rate_state=lambda: {})
    client = BudgetedClient(tradier, budget)
    hours = MarketHours()
    box: dict[str, Any] = {}
    s = settings

    def get_settings():
        return s

    tape = TapePoller(timesales_fetcher(client), settings=get_settings, clock=clock,
                      sleep=clock.sleep, monotonic=clock.mono)
    options = OptionsWatch(client, settings=get_settings, clock=clock, sleep=clock.sleep,
                           monotonic=clock.mono, is_regular=hours.is_regular)
    flow = OptionsFlowListener(options, settings=get_settings, clock=clock, sleep=clock.sleep,
                               monotonic=clock.mono, is_regular=hours.is_regular,
                               focus=lambda: box["svc"].flow_focus())
    orouter = ScriptedOpenRouter()
    gemini = nothing_found()
    llm = TieredLLM(settings=get_settings, openrouter_key="sim-key", gemini=gemini,
                    post=orouter, fetch_time=None, clock=clock, monotonic=clock.mono)
    store = MemStore([SourceRow("*", "x", "realdonaldtrump"), SourceRow("*", "x", "elonmusk"),
                      SourceRow("*", "x", "deitaone"), SourceRow("TSLA", "x", "elonmusk")])
    grader = Grader(tape, store, settings=get_settings, clock=clock, sleep=clock.sleep)
    deps = AnalystDeps(settings=get_settings, llm=llm, tape=tape, options=options, store=store,
                       clock=clock, sleep=clock.sleep, grader=grader,
                       is_regular=hours.is_regular, in_session=hours.in_session,
                       next_open=hours.next_open,
                       flow_whys=DailyBudget(lambda: s.flow_why_daily))
    pub = Pub()

    def svc():
        return box["svc"]

    async def ensure(t):
        return await svc().ensure_analyst(t)
    desk = MarketDesk(DeskDeps(settings=get_settings, llm=llm, store=store,
                               analyst_for=lambda t: svc().analyst_for(t),
                               ensure_analyst=ensure, verify_symbols=symbol_checker(client),
                               global_handles=lambda: svc().targets.global_handles,
                               publisher=pub, clock=clock))
    xs = ScriptedX(clock, POSTS)
    parts = Parts(router=Router(), listeners={"x": xs, "tape": tape, "options_flow": flow},
                  make_analyst=lambda t, c: TickerAnalyst(t, c, deps), llm=llm,
                  background={"options": options.run}, target_sinks=[options],
                  stoppers=[grader.stop], desk=desk, publisher=pub, budget=budget,
                  hours=hours,
                  summarize=lambda rows: summarize(rows, min_materiality=s.min_materiality))

    async def select_many(table, select="*", filters=None, **kw):
        return [{"symbol": "NVDA", "active": True, "source": "user"},
                {"symbol": "TSLA", "active": True, "source": "rq"}]

    async def load():
        return s, [], "db"
    service = ListenService(parts=parts, store=store, may_act=lambda: True,
                            select_many=select_many, load_settings=load,
                            names=CompanyNames(tradier_fetch(client)),
                            clock=clock, sleep=clock.sleep, monotonic=clock.mono)
    box["svc"] = service
    return {"clock": clock, "svc": service, "tradier": tradier, "budget": budget,
            "llm": llm, "or": orouter, "pub": pub, "store": store, "desk": desk,
            "grader": grader, "gemini": gemini, "xs": xs}


async def run_day(w, until: datetime):
    import asyncio
    task = asyncio.create_task(w["svc"].run())
    await w["clock"].run_until(until)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def items(w, ticker: str) -> list:
    a = w["svc"].analysts.get(ticker)
    return list(a.items) if a else []


def one(w, ticker: str, key: str):
    got = [f for f in items(w, ticker) if f.item.item_key == key]
    assert got, (ticker, key, [f.item.item_key for f in items(w, ticker)])
    return got[0]


# ------------------------------------------------------------------ the test --

async def test_trump_ban_post_flows_end_to_end():
    w = await build()
    await run_day(w, et(14, 25))
    svc, clock = w["svc"], w["clock"]
    heard = et(13, 0, 4)

    # --- the desk: routed once, published once, the repost a repeat
    desk_items = {f.item.item_key: f for f in w["desk"].items}
    ban = desk_items["x-ban"]
    assert ban.outcome == "routed"
    routed = {r["ticker"]: r for r in ban.step("decision").data["tickers"]}
    assert set(routed) == {"NVDA", "AMD", "SPY", "QQQ", "SMH"}
    assert routed["AMD"]["on_demand"] and routed["SMH"].get("derived")
    assert desk_items["x-repost"].outcome == "repeat"
    assert desk_items["x-cars"].outcome == "weak"
    assert len(w["pub"].msgs) == 1
    msg = w["pub"].msgs[0]
    assert [t["ticker"] for t in msg["tickers"]] == ["NVDA", "AMD"]
    assert {e["ticker"] for e in msg["etfs"]} == {"SPY", "QQQ", "SMH"}
    desk_calls = [c for c in w["or"].calls if c["kind"] == "desk"]
    assert len(desk_calls) == 3 and not any(c["paid"] for c in desk_calls)

    # --- NVDA (watched): strong, puts, fast
    nv = one(w, "NVDA", "x-ban")
    dec = nv.step("decision")
    assert nv.outcome == "would_trade" and dec.data["tier"] == "strong", (
        nv.step("stock").reason, nv.step("options").reason)
    assert dec.data["play"] == "long put" and dec.data["symbol"].startswith("NVDA")
    assert "P" in dec.data["symbol"]
    assert nv.step("stock").data["confirm_s"] < 120
    assert (nv.step("verdict").at - heard).total_seconds() < 30     # judged at once
    # graded to +20 min, and it kept running for the put
    g = nv.grading
    assert set(g["px"]) == {"1", "3", "5", "10", "15", "20"} and g["max_fav_pct"] >= 3.0
    # the repost reached NVDA? No: the desk stopped it (never triaged twice)
    assert not [f for f in items(w, "NVDA") if f.item.item_key == "x-repost"]

    # --- AMD (on demand): stock_only — options quiet, the move big
    amd = one(w, "AMD", "x-ban")
    assert amd.outcome == "would_trade", (amd.step("stock").reason, amd.step("options").reason,
                                          amd.step("decision").reason)
    assert amd.step("decision").data["tier"] == "stock_only"
    assert amd.step("options").ok is None
    assert svc.snapshot()["tickers"]["AMD"]["on_demand"] is True

    # --- the ETFs follow (desk items only). SMH −2.5 % on 7× is big → fires; QQQ
    # −1.2 % on ~4× with no options backing is NOT big (5× AND 0.8 %) → unconfirmed:
    # an index ETF's 1 % drift needs the options to say so.
    smh = one(w, "SMH", "x-ban")
    assert smh.outcome == "would_trade" and smh.direction == "down", smh.step("stock").reason
    qqq = one(w, "QQQ", "x-ban")
    assert qqq.outcome == "unconfirmed" and "too small" in qqq.step("decision").reason
    assert qqq.step("stock").ok is True
    # the tape's own surges on the ETFs never reach them (on-demand ETFs: desk only)
    assert svc.dropped_etf >= 1
    assert not [f for f in items(w, "SPY") if f.item.platform != "x"]

    # --- "Tesla makes great cars": weak for TSLA too, never paid
    cars = one(w, "TSLA", "x-cars")
    assert cars.outcome == "weak" and cars.step("verdict") is None

    # --- the options-first ear: TSLA calls with no news, then the break → flow_lead
    flows = [f for f in items(w, "TSLA") if f.item.platform == "options"]
    assert flows, svc.snapshot()["listeners"]["options_flow"]
    fl = flows[0]
    assert fl.step("verdict").ok is None and "no public reason" in fl.step("verdict").reason
    assert fl.outcome == "would_trade" and fl.step("decision").data["tier"] == "flow_lead", (
        fl.step("stock").reason)
    assert fl.direction == "up" and w["gemini"].calls >= 1

    # --- the read API shows it
    snap = svc.snapshot()
    assert snap["tickers"]["NVDA"]["story"] and snap["desk"]["items_today"] >= 3
    detail = await svc.ticker_detail("NVDA")
    assert any(r["item_key"] == "x-ban" and r["outcome"] == "would_trade"
               for r in detail["items"])
    rep = await svc.report(1)
    assert rep["ok"] and rep["would_trade"]["count"] >= 4

    # --- costs and load stay small
    paid = [c for c in w["or"].calls if c["paid"]]
    assert len(paid) <= 8                             # one verdict per routed analyst
    assert w["llm"].ledger.spent(clock()) < 0.05
    calls = sum(w["tradier"].calls.values())
    minutes = (et(14, 25) - et(12, 30)).total_seconds() / 60
    assert calls / minutes <= DEFAULTS.tradier_calls_per_min, w["tradier"].calls
    assert w["budget"].health()["rate_limited"] == 0
