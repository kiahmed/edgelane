"""Trial rules (spec §18.29, owner 2026-12-26): looser rules, tried where they cannot
change anything that happens today.

Three days of listening produced no signal. Before any rule is loosened for users, each
candidate is tried on the listeners' own test ledger — a ledger no user sees and no
broker copies — one change per label, so the results can be told apart:

- ``window``    a passing headline whose stock did not confirm inside the live window
                (``confirm_window_s``) is watched on, to ``trial.window_s`` after we heard
                it. Everything else is the live rule: the same stock test, the same
                options test, the same tiers.
- ``own_story`` a volume move that qualifies on the live tiers takes today's own PASSING
                headline in its direction as the reason — no search. Two cases today's
                rules drop: the move the filter ends "repeat" while that headline's story
                line is live (it is then never checked at all), and the move whose
                30-minute search finds nothing while the headline is older than that.
- ``weak_reason`` (§18.31, owner 2026-12-29) a volume move the stock AND the options
                confirmed (tier ``strong``) whose search found a reason pointing the
                move's way that is below the news bar. Until this label no ledger saw
                that case: the "unexplained" test trade needs "nothing found", and
                ``own_story`` only takes a search that found nothing. No search of its
                own. A ``stock_only`` move is recorded, not booked.
- ``options``   the stock confirmed and the options do not contradict: their backing is
                not required. What the options did is recorded on the item, so a
                threshold can be chosen later from data instead of guessed now.
                NOT the rule's own timing: the rule would enter at the first stock
                pass; a trial may only start once the live check has ended, minutes
                later, and only if the stock still passes then. So every step records
                the first pass (``first_pass_s``, ``first_pass_price``) and a move that
                passed and then faded gets a step too — the replay prices the rule
                from those, not from this ledger's late entries.

What makes it safe (the review's conditions):

a. each label books into its own ledger partition (``trader.trial_account_key``) through
   its own trader — its own limits, its own totals; the "unexplained" test trades keep
   theirs;
b. the options veto is untouched: this module calls ``options_contradicts`` as it is;
c. a trial starts only after the item's own outcome is final and saved, and writes one
   thing on the item — a ``trial`` step. It never touches the outcome, the story lines,
   the would-trade memory (``_fires``) or the counters; it keeps its own same-move
   memory per label;
d. a trial's reason search runs at priority "low" (``llm.why_trial``) with its own daily
   count (``trial.search_daily``, kept in memory: a restart starts it again), one at a
   time across all tickers, and only after the ledger says a trade could be booked;
e. its market reads run at priority "trial": they wait their turn like any ordinary
   read, in a lane of their own in the options reader — no live confirm or trade waits
   behind one, and none is handed a trial's reading as "the latest".

Nothing here runs unless the service wires ``AnalystDeps.on_trial`` and
``settings.trial.enabled`` is on. A trial never raises into the analyst.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Optional

from app.path_a.listen.budget import (CONFIRM_MAX_AGE_S, TRIAL_PRIORITY, fresh as data_age,
                                      priority)
from app.path_a.listen.listeners.tape import big_confirm, stock_confirms
from app.path_a.listen.market import options_confirms, options_contradicts
from app.path_a.listen.models import FlowItem, Verdict
from app.path_a.listen.ports import OptionSnap
from app.path_a.listen.settings import ListenSettings, big_thresholds
from app.path_a.listen.trader import TRIAL_LABELS, trial_tier

if TYPE_CHECKING:                                    # pragma: no cover
    from app.path_a.listen.analyst import TickerAnalyst

log = logging.getLogger("edgelane.path_a.listen.trial")

READ_PRIORITY = TRIAL_PRIORITY       # its own lane: never in a live read's way
SLOW_EVERY_S = 60.0                  # past the live window a trial checks once a minute
WHY_LOOKBACK_MIN = 30                # the live search's own look-back (analyst.TAPE_WHY_…)


def measured(base: Optional[OptionSnap], now: Optional[OptionSnap],
             direction: str) -> dict[str, Any]:
    """What the options did, for the record: {"read": "confirm" | "neutral" |
    "contradict" | "no reading" | "no baseline", + the matching side's numbers}."""
    if now is None:
        return {"read": "no reading"}
    if base is None:
        return {"read": "no baseline"}
    ok, _, data = options_confirms(base, now, direction)
    contra, _ = options_contradicts(base, now, direction)
    out = {k: data[k] for k in ("side", "mid_change_pct", "side_vol_delta", "opp_vol_delta")
           if k in data}
    out["read"] = "contradict" if contra else "confirm" if ok else "neutral"
    return out


class Trials:
    """One analyst's trial rules. Every entry point is safe to call always: it checks the
    switch, spawns its own task and swallows its own errors."""

    def __init__(self, analyst: "TickerAnalyst"):
        self.a = analyst
        # trial trades booked, per label: (at, direction, item id) — its own memory
        self.fires: dict[str, deque] = {x: deque(maxlen=50) for x in TRIAL_LABELS}
        self.running = 0                 # trial tasks alive (not live confirms)

    def reset(self) -> None:
        for q in self.fires.values():
            q.clear()

    # ------------------------------------------------------------- switches --

    def _on(self, label: str) -> bool:
        d = self.a.d
        if getattr(d, "on_trial", None) is None:
            return False
        t = d.settings().trial
        if not t.enabled:
            return False
        if label == "window":
            return t.window_s > d.settings().confirm_window_s
        return bool(getattr(t, label))

    def _same_move(self, label: str, direction: str, now: datetime,
                   s: ListenSettings) -> Optional[str]:
        win = timedelta(minutes=float(s.same_move_min))
        for at, d, fid in reversed(self.fires[label]):
            if d == direction and now - at < win:
                return fid
        return None

    def _spawn(self, coro: Any, label: str, f: Optional[FlowItem] = None) -> None:
        self.a._spawn(self._guard(coro, label, f), f"pa.trial.{label}.{self.a.ticker}")

    async def _guard(self, coro: Any, label: str, f: Optional[FlowItem] = None) -> None:
        self.running += 1
        try:
            with priority(READ_PRIORITY), data_age(CONFIRM_MAX_AGE_S):
                await coro
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen trial %s %s: %s", label, self.a.ticker,
                        type(e).__name__)
            # A trial that broke is said on the item — never left looking like a move
            # no rule looked at (review 2026-12-29; owner: what is not working shows as
            # a fault). The error's type leads the reason: the page reads that as a
            # check that failed, not as a market result. Nothing else on the item moves.
            if f is not None:
                try:
                    await self._note(f, label, None, f"{type(e).__name__}: the trial check "
                                     "failed", {"booked": 0, "fault": type(e).__name__})
                except asyncio.CancelledError:
                    raise
                except Exception:                                 # noqa: BLE001
                    pass
        finally:
            self.running -= 1

    # ------------------------------------------------------------ recording --

    async def _note(self, f: FlowItem, label: str, ok: Optional[bool], reason: str,
                    data: Optional[dict] = None) -> None:
        """The one thing a trial writes on an item: its ``trial`` step (one per item)."""
        if any(st.name == "trial" for st in f.steps):
            return
        self.a._step(f, "trial", ok, reason, {"label": label, "trial": True, **(data or {})})
        await self.a._save(f)

    async def _book(self, f: FlowItem, label: str, direction: str, gist: str,
                    extra: dict) -> None:
        a = self.a
        s = a.d.settings()
        now = a.d.clock()
        prior = self._same_move(label, direction, now, s)
        if prior is not None:
            await self._note(f, label, None, "no trial trade: this move already has one",
                             {**extra, "booked": 0, "same_move_of": prior})
            return
        # The move is claimed BEFORE the booking is awaited and given back if nothing
        # booked: two items of one move can be in flight at once (the volume watch's
        # second look comes 3 minutes after the first, §18.34), and "looked, awaited,
        # then recorded" let both book (review 2026-12-29).
        claim = (now, direction, f.id)
        self.fires[label].append(claim)
        booked = False
        try:
            try:
                res = await a.d.on_trial(label, a.ticker, direction, gist=gist,
                                         confidence=None, tier=trial_tier(label),
                                         heard_at=f.item.heard_at, item_id=f.id)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                res = {"booked": 0, "reason": f"booking failed ({type(e).__name__})"}
            res = dict(res or {})
            booked = int(res.get("booked") or 0) > 0
        finally:
            if not booked:
                try:
                    self.fires[label].remove(claim)
                except ValueError:
                    pass
        if booked:
            entry = res.get("entry")
            at = f" @ ${float(entry):.2f}" if isinstance(entry, (int, float)) else ""
            why = f"trial trade booked{at} (test ledger only, not a signal)"
        else:
            why = f"no trial trade: {res.get('reason') or 'not booked'}"
        await self._note(f, label, booked, why, {**extra, **res})
        if booked and label == "weak_reason":
            # the other half of the "confirmed move" rule (§18.35): its trade is booked,
            # so the move is being measured — and may be signalled while the rule is live
            await a._move_signal(f, direction, gist)

    # -------------------------------------------------------------- the check --

    async def _read(self) -> Optional[OptionSnap]:
        try:
            return await self.a._snap()
        except asyncio.CancelledError:
            raise
        except Exception:                                         # noqa: BLE001
            return None                              # held back by the budget: no reading

    async def _check(self, f: FlowItem, direction: str, since: datetime,
                     pre: Optional[OptionSnap], until: datetime, *,
                     need_tier: bool = True, every_s: float = 0.0) -> dict[str, Any]:
        """The live confirm, repeated beside it with no side effect: the same stock
        test, the same "big" rule, the same options read and veto, every
        ``confirm_every_s`` until ``until``. → {"tier": "strong" | "stock_only" | None,
        "stock": bool, "big": bool, "contradict": bool, "options": {...}, "pass_s": s
        after we heard, "snap": the reading used}. With ``need_tier`` off it stops at the
        first stock pass the options do not contradict."""
        a = self.a
        s = a.d.settings()
        t0 = f.item.heard_at
        big_x, big_m = big_thresholds(s)
        pre_x, pre_m = big_thresholds(s, premarket=True)
        big_kw = dict(volume_x=big_x, move_pct=big_m, pre_volume_x=pre_x, pre_move_pct=pre_m,
                      min_shares=s.big_min_shares, min_dollars=s.big_min_dollars,
                      min_regular=int(s.min_regular_bars))
        out: dict[str, Any] = {"tier": None, "stock": False, "big": False,
                               "contradict": False, "options": {"read": "not read"},
                               "pass_s": None, "snap": None, "checks": 0}
        contradicted = 0
        while True:
            now = a.d.clock()
            out["checks"] += 1
            bars = [b for b in a.d.tape.bars(a.ticker) if b.ts < until]
            ok_s, why_s, data_s = stock_confirms(bars, since, direction, s.volume_surge_x,
                                                 s.move_min_pct,
                                                 min_regular=int(s.min_regular_bars))
            out.update(stock=bool(ok_s), stock_why=why_s[:160], move_pct=data_s.get("move_pct"),
                       surge_x=data_s.get("surge_x"))
            big = False
            if ok_s and data_s.get("baseline") != "open":
                big, _, _ = big_confirm(bars, since, direction, now, **big_kw)
            out["big"] = bool(big)
            contradict = False
            if ok_s:
                if not a._options_live(now):
                    out["options"] = {"read": "closed"}
                else:
                    base = a.d.options.baseline(a.ticker, since) or pre
                    snap = await self._read()
                    if snap is not None and base is None:
                        pre = snap                    # a baseline for the next pass
                    out["options"] = measured(base, snap, direction)
                    out["snap"] = snap
                    contradict = out["options"]["read"] == "contradict"
                out["pass_s"] = round((now - t0).total_seconds())
            out["contradict"] = contradict
            confirm = out["options"].get("read") == "confirm"
            tier = None if (not ok_s or contradict) else (
                "strong" if confirm else "stock_only" if big else None)
            out["tier"] = tier
            if contradict:
                contradicted += 1
                if contradicted >= 2:
                    return out                       # checked twice, as live does: final
            else:
                contradicted = 0
                if tier is not None or (ok_s and not need_tier):
                    return out
            if now >= until:
                return out
            if a._after_cutoff(now):
                out["cutoff"] = True                 # no trade can open any more today
                return out
            await a.d.sleep(max(1.0, min(max(s.confirm_every_s, every_s),
                                         (until - now).total_seconds())))

    def _price_at(self, at: datetime) -> Optional[float]:
        """The close of the 1-min bar ``at`` falls in (the newest bar begun by then)."""
        last = None
        for b in self.a.d.tape.bars(self.a.ticker):
            if b.ts > at:
                break
            last = b
        return float(last.close) if last is not None else None

    def _first(self, f: FlowItem, passes: Optional[list]) -> dict[str, Any]:
        """Where the live check FIRST saw the stock pass with no options against it —
        the moment a rule that does not require the options would have entered. {} when
        it never did. ``first_pass_price`` is that minute's close, ``price_now`` the
        newest: what a trial's late start costs is the gap between them."""
        def when(x: dict) -> datetime:
            return f.item.heard_at + timedelta(seconds=float(x.get("s") or 0))
        # only a pass the rule applies to: before the options open the stricter "big"
        # rule stays, so a pass then is no entry of this rule's
        hit = next((x for x in (passes or []) if x.get("stock") and not x.get("contra")
                    and self.a._options_live(when(x))), None)
        if hit is None:
            return {}
        at = when(hit)
        bars = self.a.d.tape.bars(self.a.ticker)
        now = self.a.d.clock()
        return {"first_pass_s": hit.get("s"), "first_pass_price": self._price_at(at),
                "first_pass_move_pct": hit.get("move"), "first_pass_surge_x": hit.get("x"),
                "price_now": float(bars[-1].close) if bars else None,
                "late_s": round((now - at).total_seconds())}

    def _line_headline(self, line_item_id: str, direction: str, before: datetime,
                       s: ListenSettings) -> Optional[FlowItem]:
        """The headline of OURS behind a story line: the line's own item when that is a
        headline that passed the read; otherwise today's latest one that did (the newest
        line can be a weak headline, or an earlier volume move's found reason — neither
        is "our own headline")."""
        from app.path_a.listen.analyst import MARKET_ITEMS, passes
        h = next((x for x in self.a.items if x.id == line_item_id), None)
        if (h is not None and h.item.platform not in MARKET_ITEMS and h.verdict is not None
                and h.verdict.direction == direction and h.item.heard_at < before
                and passes(h.verdict, s)[0]):
            return h
        return self.own_headline(direction, before, s)

    @staticmethod
    def _facts(c: dict[str, Any]) -> dict[str, Any]:
        return {"tier": c.get("tier"), "pass_s": c.get("pass_s"), "big": c.get("big"),
                "move_pct": c.get("move_pct"), "surge_x": c.get("surge_x"),
                "options": c.get("options"), "checks": c.get("checks")}

    # ------------------------------------------------------- own headlines --

    def own_headline(self, direction: str, before: datetime,
                     s: ListenSettings) -> Optional[FlowItem]:
        """Today's latest headline of ours that PASSED the read and points ``direction``
        (a story line exists for weak relevant items too — those do not count), heard
        before ``before``."""
        from app.path_a.listen.analyst import MARKET_ITEMS, et_day, passes
        today = et_day(before)
        for x in reversed(self.a.items):
            if x.day != today or x.item.platform in MARKET_ITEMS or x.verdict is None:
                continue
            if x.item.heard_at >= before or x.verdict.direction != direction:
                continue
            if passes(x.verdict, s)[0]:
                return x
        return None

    def _story_facts(self, f: FlowItem, h: FlowItem) -> dict[str, Any]:
        since = f.item.published_at or f.item.heard_at
        age = (f.item.heard_at - h.item.heard_at).total_seconds() / 60.0
        return {"headline_id": h.id, "headline_age_min": round(age, 1),
                "headline_outcome": h.outcome,
                # the move had begun before the headline reached us: its own case
                "underway": since < h.item.heard_at}

    # ---------------------------------------------------------- entry points --

    def after_repeat(self, f: FlowItem, line_item_id: str) -> None:
        """A volume move the filter ended "repeat — already explained by today's story".
        Live never checks it. ``own_story`` does, beside the filter."""
        if not self._on("own_story") or f.item.platform != "tape":
            return
        direction = (f.item.meta or {}).get("direction")
        if direction not in ("up", "down"):
            return
        self._spawn(self._own_story_repeat(f, direction, line_item_id), "own_story", f)

    async def _own_story_repeat(self, f: FlowItem, direction: str, line_item_id: str) -> None:
        a = self.a
        s = a.d.settings()
        now = a.d.clock()
        if a._after_cutoff(now) or not a._in_session(now):
            return
        h = self._line_headline(line_item_id, direction, f.item.heard_at, s)
        if h is None or h is f:
            return                                   # no passing headline of ours: no reason
        since = f.item.published_at or f.item.heard_at
        pre = None
        if a.d.options.baseline(a.ticker, since) is None and a._options_live(now):
            pre = await self._read()
        until = f.item.heard_at + timedelta(seconds=s.confirm_window_s)
        c = await self._check(f, direction, since, pre, until)
        facts = {**self._facts(c), **self._story_facts(f, h), "case": "repeat"}
        if h.outcome == "would_trade":
            await self._note(f, "own_story", None, "no trial trade: the headline itself "
                             "already made a signal", {**facts, "booked": 0})
            return
        if c["tier"] is None:
            why = ("the options contradict the move" if c["contradict"]
                   else "the move did not qualify" if not c["stock"]
                   else "the move is too small without the options' backing")
            await self._note(f, "own_story", None, f"no trial trade: {why}",
                             {**facts, "booked": 0})
            return
        await self._book(f, "own_story", direction, h.verdict.gist or h.item.headline, facts)

    def after_confirm(self, f: FlowItem, v: Verdict, pre: Optional[OptionSnap], *,
                      ok_s: bool, ok_o: Optional[bool], contradict: bool, big: bool,
                      tier0: Optional[str], move_first: bool, flow_lead: bool,
                      searched: Optional[str], snap: Optional[OptionSnap],
                      passes: Optional[list] = None) -> None:
        """The item's live check has ended and is saved. ``tier0`` is the tier the stock
        and the options reached (before any reason search); ``searched`` is how a volume
        move's search ended: None (not a volume move, or a reason was found), "none"
        (searched, nothing), "not_searched" (cap / error), "same_move", "unqualified",
        "weak" (a reason in the move's direction, below the news bar), or "other" (a
        reason was found and rejected for another cause). ``passes``: every pass of the
        live check ({"s", "stock", "contra", "move", "x"})."""
        from app.path_a.listen.analyst import MARKET_ITEMS
        if flow_lead or f.outcome != "unconfirmed" or v.direction not in ("up", "down"):
            return
        clean = ok_s and not contradict              # how the live check ended
        first = self._first(f, passes)
        if not move_first:
            if f.item.platform in MARKET_ITEMS:
                return        # an options-flow item's found reason never took the read
            if not ok_s and self._on("window"):
                self._spawn(self._window(f, v, pre, first), "window", f)
            elif not clean:
                if first and self._on("options"):
                    self._spawn(self._faded(f, first, "headline", ok_s), "options", f)
            elif tier0 is None and self._on("options"):
                self._spawn(self._options_news(f, v, pre, snap, first), "options", f)
            return
        if tier0 is not None:
            if searched in ("none", "not_searched") and self._on("own_story"):
                self._spawn(self._own_story_unexplained(f, v, tier0, searched), "own_story", f)
            elif searched == "weak" and self._on("weak_reason"):
                self._spawn(self._weak_reason(f, v, tier0, pre, passes), "weak_reason", f)
        elif searched == "unqualified" and self._on("options"):
            if clean:
                self._spawn(self._options_move(f, v, pre, snap, first), "options", f)
            elif first:
                self._spawn(self._faded(f, first, "move", ok_s), "options", f)

    async def _faded(self, f: FlowItem, first: dict[str, Any], case: str,
                     ok_s: bool) -> None:
        """The stock passed, with no options against it, and no longer did when the live
        check ended. The rule this label stands for would have entered at that pass; a
        trial cannot (it starts after the live check). Recorded, so those entries are
        not left out of the count: nothing is booked."""
        then = "the stock faded" if not ok_s else "the options turned against it"
        await self._note(f, "options", None,
                         f"no trial trade: the stock passed at {first.get('first_pass_s')} s, "
                         f"then {then} before the live check ended",
                         {**first, "case": f"{case}_{'faded' if not ok_s else 'vetoed'}",
                          "faded": True, "booked": 0})

    async def _own_story_unexplained(self, f: FlowItem, v: Verdict, tier0: str,
                                     searched: str) -> None:
        """A qualifying move whose search found no reason — but we heard one ourselves,
        earlier than the search looks back."""
        a = self.a
        s = a.d.settings()
        h = self.own_headline(v.direction, f.item.heard_at, s)
        if h is None:
            return                                   # no headline of ours: not this trial's case
        facts = {"tier": tier0, **self._story_facts(f, h), "case": "search_" + searched}
        if h.outcome == "would_trade":
            await self._note(f, "own_story", None, "no trial trade: the headline itself "
                             "already made a signal", {**facts, "booked": 0})
            return
        await self._book(f, "own_story", v.direction, h.verdict.gist or h.item.headline, facts)

    async def _weak_reason(self, f: FlowItem, v: Verdict, tier0: str,
                           pre: Optional[OptionSnap], passes: Optional[list]) -> None:
        """A qualifying move whose search found a reason in its direction that is below
        the news bar (§18.31). ``strong`` is booked; ``stock_only`` is recorded. The
        search already ran: none is made here, and — like every trial — no price read
        of its own, so how old the newest bar is goes on the record."""
        a = self.a
        s = a.d.settings()
        now = a.d.clock()
        st = next((x for x in f.steps if x.name == "verdict"), None)
        d = dict(getattr(st, "data", None) or {})
        r = dict(d.get("rating") or {})
        sent, mat = r.get("sentiment"), r.get("materiality")
        gist = str(d.get("gist") or "")[:300]
        since = f.item.published_at or f.item.heard_at
        # the pass that reached the tier: where a rule that needs no reason at all
        # would enter — before the search. Only these fields can price that.
        hit = (passes or [{}])[-1] or {}
        tier_at = f.item.heard_at + timedelta(seconds=float(hit.get("s") or 0))
        bars = a.d.tape.bars(a.ticker)
        last = bars[-1] if bars else None
        h = self.own_headline(v.direction, f.item.heard_at, s)
        other = {x: fid for x in TRIAL_LABELS if x != "weak_reason"
                 and (fid := self._same_move(x, v.direction, now, s)) is not None}
        facts: dict[str, Any] = {
            "tier": tier0, "case": "weak_reason",
            "tier_pass_s": hit.get("s"), "tier_pass_price": self._price_at(tier_at),
            "tier_pass_move_pct": hit.get("move"), "tier_pass_surge_x": hit.get("x"),
            "search_s": round(float(st.latency_s), 1)
            if st is not None and isinstance(st.latency_s, (int, float)) else None,
            "price_now": float(last.close) if last is not None else None,
            "last_bar_at": last.ts.isoformat() if last is not None else None,
            "bar_age_s": round((now - last.ts).total_seconds()) if last is not None else None,
            # a bar begun after the live check's last pass (the search started then):
            # without one the re-check below judges the bars the live check already
            # judged. (A bar begun after the search ENDED cannot exist yet — the trial
            # runs the moment the search ends.)
            "bars_fresh": bool(last is not None and last.ts > tier_at),
            "sentiment": sent, "materiality": mat, "confidence": r.get("confidence"),
            "min_sentiment": s.min_sentiment, "min_materiality": s.min_materiality,
            "gist": gist, "sources": list(d.get("sources") or [])[:3],
            "headline_id": h.id if h is not None else None,
            "test_trade_of": a._test_move(v.direction, now, s),
            "trial_of": other or None}
        rated = all(isinstance(x, (int, float)) and not isinstance(x, bool) and x == x
                    for x in (sent, mat))
        if d.get("unrated") or not rated:
            # a rating the answer did not give was read as 0.0: not a reason judged weak
            await self._note(f, "weak_reason", None, "no trial trade: the reason found "
                             "came without a rating", {**facts, "unrated": True, "booked": 0})
            return
        facts["failed"] = ([x for x, low in (("sentiment", abs(sent) < s.min_sentiment),
                                             ("materiality", mat < s.min_materiality)) if low])
        if tier0 != "strong":
            await self._note(f, "weak_reason", None, "no trial trade: recorded only — the "
                             "options did not back this move (this rule books stock and "
                             "options confirmed)", {**facts, "booked": 0})
            return
        if not a._options_live(now) or a._after_cutoff(now):
            await self._note(f, "weak_reason", None, "no trial trade: no trade can open now",
                             {**facts, "booked": 0})
            return
        c = await self._check(f, v.direction, since, pre, now, need_tier=False)
        facts.update(stock=c["stock"], options=c["options"], move_pct=c["move_pct"],
                     surge_x=c["surge_x"], faded=bool(not c["stock"] or c["contradict"]))
        if facts["faded"]:
            then = ("the stock no longer passes" if not c["stock"]
                    else "the options now contradict the move")
            await self._note(f, "weak_reason", None,
                             f"no trial trade: the move faded during the search ({then})",
                             {**facts, "booked": 0})
            return
        # said on the record, never as "still holds", when no bar is newer than the search
        facts["recheck"] = ("still passes on a newer price" if facts["bars_fresh"]
                            else "no newer price since the search")
        await self._book(f, "weak_reason", v.direction, gist or f.item.headline, facts)

    async def _window(self, f: FlowItem, v: Verdict, pre: Optional[OptionSnap],
                      first: Optional[dict] = None) -> None:
        """A passing headline the stock did not confirm in the live window: watched on.
        (``first``: it passed inside the live window and faded — kept on this step for
        the ``options`` rule's count, since an item has one trial step.)"""
        a = self.a
        s = a.d.settings()
        since = f.item.published_at or f.item.heard_at
        until = f.item.heard_at + timedelta(seconds=int(s.trial.window_s))
        if a.d.clock() >= until:
            return
        c = await self._check(f, v.direction, since, pre, until, every_s=SLOW_EVERY_S)
        facts = {**self._facts(c), "window_s": int(s.trial.window_s),
                 "live_window_s": s.confirm_window_s,
                 **({**first, "faded": True} if first else {})}
        if not a._in_session(a.d.clock()):
            await self._note(f, "window", None, "no trial trade: the session ended",
                             {**facts, "booked": 0})
            return
        if c["tier"] is None:
            why = ("the options contradict the move" if c["contradict"]
                   else "the stock had not confirmed by the last time a trade can open"
                   if not c["stock"] and c.get("cutoff")
                   else f"the stock did not confirm in {int(s.trial.window_s) // 60} min either"
                   if not c["stock"]
                   else "the stock confirmed late, too small without the options' backing")
            await self._note(f, "window", None, f"no trial trade: {why}", {**facts, "booked": 0})
            return
        await self._book(f, "window", v.direction, v.gist or f.item.headline, facts)

    async def _options_news(self, f: FlowItem, v: Verdict, pre: Optional[OptionSnap],
                            snap: Optional[OptionSnap],
                            first: Optional[dict] = None) -> None:
        """A passing headline the stock confirmed, the options neither backed nor
        contradicted, and the move was not "big": live says too small."""
        a = self.a
        since = f.item.published_at or f.item.heard_at
        now = a.d.clock()
        if not a._options_live(now):
            return        # before the options open the stricter "big" rule stays (decided)
        base = a.d.options.baseline(a.ticker, since) or pre
        facts = {"tier": None, "options": measured(base, snap, v.direction),
                 "case": "headline", **(first or {})}
        await self._book(f, "options", v.direction, v.gist or f.item.headline, facts)

    async def _options_move(self, f: FlowItem, v: Verdict, pre: Optional[OptionSnap],
                            snap: Optional[OptionSnap],
                            first: Optional[dict] = None) -> None:
        """A volume move the stock confirmed, options neutral, not "big": live never
        looks for its reason. The trial does — at low priority, a few a day — and the
        reason has to pass the same bar as live's."""
        a = self.a
        s = a.d.settings()
        now = a.d.clock()
        if not a._options_live(now) or a._after_cutoff(now):
            return
        since = f.item.published_at or f.item.heard_at
        base = a.d.options.baseline(a.ticker, since) or pre
        facts: dict[str, Any] = {"tier": None, "options": measured(base, snap, v.direction),
                                 "case": "move", **(first or {})}
        if self._same_move("options", v.direction, now, s) is not None:
            return                                   # no search is paid for a repeat
        # nor for a trade the ledger would refuse anyway (paper off, a limit, the window)
        room = getattr(a.d, "trial_room", None)
        full = await room("options", a.ticker, v.direction) if room is not None else None
        if full:
            await self._note(f, "options", None, f"no trial trade: {full} (not searched)",
                             {**facts, "booked": 0, "searched": False, "reason": full})
            return
        why_fn = getattr(a.d.llm, "why_trial", None)
        budget = getattr(a.d, "trial_whys", None)
        if why_fn is None or budget is None or not budget.take(now):
            await self._note(f, "options", None, "no trial trade: reason not searched "
                             "(the trial's daily searches are used)",
                             {**facts, "booked": 0, "searched": False})
            return
        res = await why_fn(a.ticker, a.company, f.item.headline,
                           since - timedelta(minutes=WHY_LOOKBACK_MIN), now)
        cost = float(getattr(res.step, "cost_usd", 0.0) or 0.0)
        facts.update(searched=True, search_cost_usd=round(cost, 4),
                     search_s=round((a.d.clock() - now).total_seconds()),
                     sources=list(res.sources)[:3])
        r = res.verdict
        from app.path_a.listen.analyst import passes
        if r is None:
            why = "no reason found"
        elif r.direction != v.direction:
            why = "the reason found points another way"
        elif not passes(r, s)[0]:
            why = "the reason found is too weak"
        else:
            why = ""
        if why:
            await self._note(f, "options", None, f"no trial trade: {why}",
                             {**facts, "booked": 0})
            return
        # the search took time: the stock test must hold now, and the options must still
        # not contradict (one more check, no waiting). It is judged on the bars the tape
        # holds — a trial makes no price read of its own — so their age is recorded.
        after = a.d.clock()
        c = await self._check(f, v.direction, since, pre, after, need_tier=False)
        bars = a.d.tape.bars(a.ticker)
        facts.update(options=c["options"], move_pct=c["move_pct"], surge_x=c["surge_x"],
                     reason=(r.gist or "")[:160],
                     bar_age_s=round((after - bars[-1].ts).total_seconds()) if bars else None)
        if not c["stock"] or c["contradict"]:
            await self._note(f, "options", None, "no trial trade: the move no longer holds "
                             "after the search" if not c["stock"] else
                             "no trial trade: the options contradict the move",
                             {**facts, "booked": 0})
            return
        await self._book(f, "options", v.direction, r.gist or f.item.headline, facts)
