"""Headlines and volume surges, replayed from the archive (read-only; spec §18.29 step 1).

    .venv/bin/python tools/path_a_relate.py --since 2026-12-23 [--until 2026-12-31] \\
        [--out <file.md>]

What it answers, for every stored day that has minute bars (``pa_minute_data``, kept 90
days, bars from 2026-12-23) — the owner's question (2026-12-26): how do volume surges
relate to earlier news, and news to later surges in the direction of its sentiment?

0. **Does the replay reproduce the past?** Every stored item that has a saved stock
   step is replayed on the bars its live check had and compared with what was saved;
   every saved options answer is recomputed from the archived readings. Trust nothing
   below until this section says the two agree — and read what it says is NOT proven.
1. **Headlines** the read found relevant with a direction (passed and weak — the weak
   ones are the comparison group): the surges before and after, with and against the
   headline; how far the price had already moved; the FIRST minute the live stock test
   passes inside 5 / 15 / 30 minutes; what the price did from that minute.
2. **The control** for a longer window: the same first-pass test at every eligible
   minute of the same ticker (no random draw) — far from any headline, same time of
   day — in both directions. A pass rate without it means nothing: over 30 minutes the
   test passes often by chance.
3. **Surges** (found on the bars, not from surge items): the nearest earlier and later
   headline; and, for the "own story" idea, what the price did after a surge that had
   an earlier passing headline in its direction, against one that had none.
4. **What the stored items say**: surges ended "repeat" under an unconfirmed headline,
   and "no public reason" moves against the same day's stored headlines.
5. **The trial rules and the test trades** (§18.29, §18.31): what each rule recorded,
   and — for the question "should a move the stock and the options confirmed be a signal
   without news?" — the price after such a move, measured from the pass that REACHED
   THE TIER (before any reason search), for moves with a weak reason and with none.
   An option trade's own result is in its ledger; this is the stock, one clock for all.
   The §18.31 bar is printed last: moves with a CLOSED test trade, once each, with
   those trades' own ledger results (the two test ledgers are read for it).

How it is kept honest: it calls the app's own ``stock_confirms`` / ``big_confirm`` /
``detect_surge`` / ``options_confirms`` with the settings in force (printed), so it cannot
drift from the live rules. Bars are cut at each simulated minute — finished bars only;
live also sees the unfinished bar, so timing can be off by about a minute. Options: the
answer live saved on the item is used wherever there is one. Elsewhere the archived
readings are used and marked "~" (approximate): the archive keeps 3 strikes a side where
live compares up to 6, and a reading can be minutes after the surge (the delay is
printed). "No reading" is its own answer, never neutral and never a pass.

Selects only: no write, no LLM, no market-data call. The one broker read is the market
calendar (one call per month in the range) for each day's real close — a half day's
afternoon is not regular session; if it cannot be read the report says so at the top and
16:00 is assumed. Keys are read in code and never printed. The report holds market data
and our own verdicts, no headline text; keep it out of git.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import supabase_admin as sb                                    # noqa: E402
from app.path_a.contracts import Bar                                    # noqa: E402
from app.path_a.listen import settings as LS                            # noqa: E402
from app.path_a.listen.analyst import MARKET_ITEMS                      # noqa: E402
from app.path_a.listen.listeners.tape import (bar_end, big_confirm,     # noqa: E402
                                              detect_surge, stock_confirms)
from app.path_a.listen.market import options_confirms, options_contradicts  # noqa: E402
from app.path_a.listen.ports import OptionLeg, OptionSnap               # noqa: E402
from app.path_a.listen.settings import big_thresholds                   # noqa: E402

ET = ZoneInfo("America/New_York")
WINDOWS = (5, 15, 30)                 # minutes: the live window, and the two asked about
AFTER = (15, 30)                      # minutes after a pass / a surge: the price result
SAME_STORY_MIN = 30                   # posts of one story inside this count once
CONTROL_CLEAR_AFTER = 60              # a control minute starts ≥ this long after a headline
CONTROL_TOD_MIN = 60                  # … and within this of the headline's time of day
SURGE_RUN_MIN = 15                    # surges of one run (the ear's cooldown) count once
OPT_NOW_WITHIN_MIN = 10               # an option reading this soon after counts as "now"
REG_FIRST = time(9, 35)               # the first minute with a regular baseline
PRICE_SLACK_MIN = 3                   # a price this old still counts as "the price then"
ITEM_MATCH_MIN = 3                    # a stored surge item this close is "the same surge"
SAME_READING_S = 1.5                  # an archived reading this close is the saved one
FEW_POSTS = 20                        # fewer passing posts than this: say "too few" up top
                                      # (a placeholder until the owner sets the go-live bar)


def ts(x: Any) -> Optional[datetime]:
    if not x:
        return None
    return datetime.fromisoformat(str(x).replace("Z", "+00:00")).astimezone(ET)


def js(x: Any, default: Any) -> Any:
    if isinstance(x, str):
        try:
            return json.loads(x)
        except ValueError:
            return default
    return default if x is None else x


def hm(t: datetime) -> str:
    return t.astimezone(ET).strftime("%H:%M")


def pct(a: Optional[float], b: Optional[float], k: float = 1.0) -> Optional[float]:
    if not a or not b or a <= 0:
        return None
    return round(k * (b / a - 1.0) * 100.0, 3)


def med(xs: Sequence[Optional[float]]) -> Optional[float]:
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 3) if xs else None


def sp(x: Optional[float]) -> str:
    return "–" if x is None else f"{x:+.2f}%"


def rate(n: int, d: int) -> str:
    return f"{n}/{d}" + (f" ({100.0 * n / d:.0f}%)" if d else "")


# ------------------------------------------------------------------ the data --

async def read_all(table: str, select: str, filters: dict, order: str,
                   page: int = 1000) -> list[dict]:
    """Every row. ``order`` must end in a unique key, or a page boundary inside a tie can
    skip or repeat rows."""
    out: list[dict] = []
    while True:
        got = await sb.select_many(table, select, filters, order, page, offset=len(out))
        if got is None:
            raise SystemExit(f"could not read {table}")
        out += got
        if len(got) < page:
            return out


def independent(minutes: Sequence[datetime], span: int = max(WINDOWS)) -> int:
    """How many windows of ``span`` minutes starting at these minutes do not overlap."""
    n, free = 0, None
    for m in sorted(minutes):
        if free is None or m >= free:
            n += 1
            free = m + timedelta(minutes=span)
    return n


class Day:
    """One ticker's stored day: its 1-min bars and option readings."""

    def __init__(self, ticker: str, day: date, bars: list, options: list,
                 close: Optional[datetime] = None):
        self.ticker, self.day = ticker, day
        base = datetime.combine(day, time(0), tzinfo=ET)
        self.close = close or datetime.combine(day, time(16, 0), tzinfo=ET)
        self.bars: list[Bar] = [
            Bar(ts=base + timedelta(minutes=int(b[0])), open=float(b[1]), high=float(b[2]),
                low=float(b[3]), close=float(b[4]), volume=int(b[5]))
            for b in bars if isinstance(b, list) and len(b) >= 6]
        self.bars.sort(key=lambda b: b.ts)
        self.snaps: list[OptionSnap] = []
        for o in options or []:
            try:
                h, m, s = (int(x) for x in str(o["t"]).split(":"))
                at = base + timedelta(hours=h, minutes=m, seconds=s)
                legs = lambda rows: tuple(OptionLeg(strike=float(r[0]), bid=float(r[1]),   # noqa: E731
                                                    ask=float(r[2]), volume=int(r[3]))
                                          for r in rows or [])
                self.snaps.append(OptionSnap(ticker, at, float(o["s"]), str(o["e"]),
                                             legs(o.get("c")), legs(o.get("p"))))
            except (KeyError, TypeError, ValueError):
                continue
        self.snaps.sort(key=lambda x: x.at)
        self._surges: Optional[list[dict]] = None
        self._first: dict[tuple, Optional[int]] = {}

    def upto(self, now: datetime) -> list[Bar]:
        """The bars finished by ``now`` (what a check at ``now`` can see, at most)."""
        lo, hi = 0, len(self.bars)
        while lo < hi:
            mid = (lo + hi) // 2
            if bar_end(self.bars[mid]) <= now:
                lo = mid + 1
            else:
                hi = mid
        return self.bars[:lo]

    def regular(self, t: datetime, last: Optional[datetime] = None) -> bool:
        """``t`` is a regular-session minute with a baseline (and ≤ ``last``)."""
        return t.time() >= REG_FIRST and t < (last or self.close)

    def close_at(self, now: datetime) -> Optional[float]:
        """The last close by ``now`` — None when it is older than PRICE_SLACK_MIN, or
        ``now`` is past the day's regular close (an after-hours price is no result)."""
        b = self.upto(now)
        if not b or now > self.close or bar_end(b[-1]) < now - timedelta(minutes=PRICE_SLACK_MIN):
            return None
        return b[-1].close

    def surges(self, s: LS.ListenSettings) -> list[dict]:
        """Every finished bar the tape ear's own rule calls a surge."""
        if self._surges is None:
            out = []
            for i in range(len(self.bars)):
                got = detect_surge(self.bars[: i + 1], s.volume_surge_x, s.move_min_pct)
                if got:
                    out.append({"end": bar_end(self.bars[i]), "from": got["move_from"],
                                "dir": got["direction"], "x": got["rel_volume"],
                                "ret": got["ret_pct"]})
            self._surges = out
        return self._surges

    def has_window(self, start: datetime, window: int) -> bool:
        """``window`` minutes from ``start`` end by the day's regular close."""
        return start.replace(second=0, microsecond=0) + timedelta(minutes=window) <= self.close

    def first_pass(self, since: datetime, direction: str, window: int,
                   s: LS.ListenSettings, heard: Optional[datetime] = None) -> Optional[int]:
        """The first whole minute after we heard (≤ ``window``) at which the live stock
        test — measured from ``since``, as live measures it — passes for ``direction``.
        Live's window runs from when it HEARD the item, so a late post is never credited
        with a pass before we knew. None = it never does."""
        start = (heard or since).replace(second=0, microsecond=0)
        key = (since.replace(second=0, microsecond=0), start, direction)
        if key not in self._first:
            hit = None
            for k in range(1, max(WINDOWS) + 1):
                ok, _, _ = stock_confirms(self.upto(start + timedelta(minutes=k)), since,
                                          direction, s.volume_surge_x, s.move_min_pct,
                                          min_regular=int(s.min_regular_bars))
                if ok:
                    hit = k
                    break
            self._first[key] = hit
        hit = self._first[key]
        return hit if hit is not None and hit <= window else None

    def after(self, when: datetime, direction: str) -> dict:
        """The price result from ``when``: the move in ``direction`` after AFTER minutes."""
        k = 1.0 if direction == "up" else -1.0
        p0 = self.close_at(when)
        return {m: pct(p0, self.close_at(when + timedelta(minutes=m)), k) for m in AFTER}

    def options(self, since: datetime, when: datetime,
                direction: str) -> tuple[str, Optional[float]]:
        """("confirm" | "contradict" | "neutral" | "no reading", minutes from ``when`` to
        the reading used) from the archived readings — approximate: 3 strikes a side, and
        the reading can be minutes late."""
        base = next((x for x in reversed(self.snaps) if x.at < since), None)
        now = next((x for x in self.snaps
                    if when <= x.at <= when + timedelta(minutes=OPT_NOW_WITHIN_MIN)), None)
        if base is None or now is None:
            return "no reading", None
        ok, _, _ = options_confirms(base, now, direction)
        if not ok and options_contradicts(base, now, direction)[0]:
            ans = "contradict"                # live vetoes the move: no tier, "big" or not
        else:
            ans = "confirm" if ok else "neutral"
        return ans, round((now.at - when).total_seconds() / 60, 1)

    def snap_at(self, when: Optional[datetime]) -> Optional[OptionSnap]:
        """The archived reading taken at ``when`` (the archive keeps whole seconds)."""
        if when is None:
            return None
        return next((x for x in self.snaps
                     if abs((x.at - when).total_seconds()) <= SAME_READING_S), None)


# ------------------------------------------------------------------ the items --

def steps(r: dict) -> list[dict]:
    return js(r.get("steps"), [])


def step(r: dict, name: str) -> dict:
    return next((x for x in reversed(steps(r)) if x.get("name") == name), {})


def verdict(r: dict) -> dict:
    return js(r.get("verdict"), {})


def is_news(r: dict) -> bool:
    return r.get("platform") not in MARKET_ITEMS


def post_of(r: dict) -> str:
    """One post can make a row for several tickers: they share its key."""
    return str(r.get("item_key") or r.get("id"))


def saved_options(r: dict) -> Optional[str]:
    """What live's own options check said on this item: "confirm" | "contradict" |
    "neutral" | None (not read)."""
    o = step(r, "options")
    data = o.get("data") or {}
    if o.get("ok") is True:
        return "confirm"
    if data.get("contradict"):
        return "contradict"
    return "neutral" if data.get("base_at") else None


def directed(r: dict) -> bool:
    v = verdict(r)
    return bool(v.get("relevant")) and v.get("direction") in ("up", "down")


def passed(r: dict, s: LS.ListenSettings) -> bool:
    v = verdict(r)
    return (directed(r) and v.get("is_new", True) is not False
            and abs(float(v.get("sentiment") or 0)) >= s.min_sentiment
            and float(v.get("materiality") or 0) >= s.min_materiality)


def since_of(r: dict) -> datetime:
    return ts(r.get("published_at")) or ts(r["heard_at"])


def one_per_story(rows: list[dict]) -> list[dict]:
    """Posts of one story (same ticker, day and direction inside SAME_STORY_MIN) once."""
    out: list[dict] = []
    last: dict[tuple, datetime] = {}
    for r in sorted(rows, key=lambda x: since_of(x)):
        key = (r["ticker"], verdict(r)["direction"])
        t = since_of(r)
        if key in last and (t - last[key]) <= timedelta(minutes=SAME_STORY_MIN):
            last[key] = t
            continue
        last[key] = t
        out.append(r)
    return out


def tier_pass_at(r: dict) -> Optional[datetime]:
    """When the live check reached its tier on this item — before any reason search:
    the heard time plus the LAST entry of the saved passes (the trial step keeps the
    same number as ``tier_pass_s``). None when the item saved no pass."""
    t0 = ts(r.get("heard_at"))
    if t0 is None:
        return None
    sec = (step(r, "trial").get("data") or {}).get("tier_pass_s")
    if not isinstance(sec, (int, float)) or isinstance(sec, bool):
        ps = (step(r, "stock").get("data") or {}).get("passes") or []
        sec = ps[-1].get("s") if ps and isinstance(ps[-1], dict) else None
    if not isinstance(sec, (int, float)) or isinstance(sec, bool):
        return None
    return t0 + timedelta(seconds=float(sec))


def no_news_kind(r: dict) -> Optional[str]:
    """Which "confirmed, no passing reason" case a volume move is, from what the item
    saved — never from whether a ledger was switched on:

    - "weak reason" / "weak reason, stock only": the search found a reason in the move's
      direction below the bar (the ``weak_reason`` trial step; the tier from the options
      step when a step that broke saved none). A reason that came back without a rating
      is not a weak one and is left out.
    - "no reason" / "no reason, stock only": the search ran and found nothing (the
      verdict step's ``found_nothing``). The first is the "unexplained" test trade's
      case whether or not that ledger was on; its ``test`` step only says if it booked.
    - a weak reason stored with no trial step (before the rule, or with it off) is a
      case of its own, and says when the rating was not saved.

    None = none of these (a headline, a reason that passed, one pointing another way,
    a search that was not made)."""
    if is_news(r):
        return None
    tr = step(r, "trial").get("data") or {}
    v = step(r, "verdict").get("data") or {}
    strong = step(r, "options").get("ok") is True
    only = "" if strong else ", stock only"
    if tr.get("label") == "weak_reason":
        if tr.get("unrated"):
            return None
        tier = tr.get("tier") or ("strong" if strong else "stock_only")
        return "weak reason" if tier == "strong" else "weak reason, stock only"
    if v.get("found_nothing") is True:
        return f"no reason{only}"
    if v.get("fail") == "weak":
        if "rating" in v and v.get("unrated"):
            return None
        return (f"weak reason{only} (no trial step"
                + ("" if "rating" in v else "; rating not saved") + ")")
    return None


def move_booked(r: dict) -> bool:
    """A test-ledger trade was booked on this item (by the weak_reason trial, or as an
    "unexplained" test trade). Booked is not closed: results are in the ledgers."""
    tr = step(r, "trial").get("data") or {}
    return (tr.get("label") == "weak_reason" and int(tr.get("booked") or 0) > 0) \
        or step(r, "test").get("ok") is True


BAR_KINDS = ("weak reason", "no reason")    # the cases the §18.31 bar is counted on
BAR_LEDGERS = ("listen_test", "listen_trial_weak_reason")
BAR_MOVES = 30


def iid(x: Any) -> str:
    """An item id as one spelling: the engine writes the bare hex (on a trade, in
    ``same_move_of``), the items table returns the same id as a dashed uuid."""
    return str(x or "").replace("-", "").lower()


def net_pct(t: dict) -> Optional[float]:
    """A closed test trade's result AFTER the spread and the fees, in percent of the
    premium paid: the ledger's saved ``net_usd`` (realised − fees; it fills at the ask
    and marks at the bid) over entry premium × 100 × contracts. ``realised_pct`` is not
    used — it leaves the fees out, and $1.30 a round trip is points on a cheap option.
    None = no saved net result (never a fall-back to the gross figure)."""
    net = (js(t.get("detail"), {}) or {}).get("net_usd")
    try:
        paid = float(t.get("entry_premium")) * 100.0 * int(t.get("contracts"))
        if isinstance(net, bool) or paid <= 0:
            return None
        return float(net) / paid * 100.0
    except (TypeError, ValueError):
        return None


def is_closed(t: dict) -> bool:
    return str(t.get("status") or "") != "open"


def first_closed(trades: Sequence[dict]) -> Optional[dict]:
    """Of a move's test-ledger trades, the closed one that opened first and has a saved
    net result — a move can book in both ledgers, and then counts once (§18.31)."""
    done = [t for t in trades if is_closed(t) and net_pct(t) is not None]
    return min(done, key=lambda t: str(t.get("opened_at") or "")) if done else None


async def read_ledgers(d0: date) -> Optional[list[dict]]:
    """The two test ledgers' trades opened since ``d0`` (select only). None when the
    read failed: the report then says so — it neither stops nor prints a zero."""
    try:
        return await read_all(
            "pa_paper_trades",
            "trade_id,account_key,ticker,status,opened_at,closed_at,entry_premium,"
            "contracts,detail,tca",
            {"account_key": f"in.({','.join(BAR_LEDGERS)})", "opened_at": f"gte.{d0}"},
            "opened_at.asc,trade_id.asc")
    except (Exception, SystemExit) as e:                          # noqa: BLE001
        print(f"test ledgers not read: {type(e).__name__}", file=sys.stderr)
        return None


def trial_section(items: list[dict], day_of: Any, same_move_min: float = 25.0,
                  trades: Optional[Sequence[dict]] = None) -> list[str]:
    """Section 5: the trial steps as recorded, and the stock after a confirmed move that
    had no passing reason — from the tier pass and from when the trial ran. One MOVE is
    counted once: the volume watch looks again after its pause, so a later item of the
    same ticker and direction inside ``same_move_min`` is a repeat of that move, printed
    beside it, not counted. The window runs from the move's latest BOOKED item, as
    live's does, or from its first item while none has booked. ``trades``: the two test
    ledgers' rows (None = not read) — joined to the moves by item id for the bar."""
    L: list[str] = []
    w = L.append
    w("\n## 5. The trial rules and the test trades")
    by: dict[str, Counter] = defaultdict(Counter)
    for r in items:
        d = step(r, "trial").get("data") or {}
        if not d.get("label"):
            continue
        c = by[str(d["label"])]
        c["steps"] += 1
        c["booked"] += 1 if int(d.get("booked") or 0) > 0 else 0
        c["repeat"] += 1 if d.get("same_move_of") else 0
        c["fault"] += 1 if d.get("fault") else 0
        c["faded"] += 1 if d.get("faded") else 0
    w("")
    if not by:
        w("No trial step is stored in this range.")
    else:
        w("| rule | items it looked at | trade booked | same move again | move faded | check failed |")
        w("|---|---|---|---|---|---|")
        for label in sorted(by):
            c = by[label]
            w(f"| {label} | {c['steps']} | {c['booked']} | {c['repeat']} | {c['faded']} | "
              f"{c['fault']} |")
    moves: list[dict] = []                 # one per move: its first item, and the repeats
    skipped = 0
    for r in sorted(items, key=lambda x: str(x.get("heard_at"))):
        kind = no_news_kind(r)
        di = r.get("direction")
        if kind is None or di not in ("up", "down"):
            continue
        d, t = day_of(r), tier_pass_at(r)
        if d is None or t is None:
            skipped += 1
            continue
        first = next((m for m in reversed(moves) if m["ticker"] == r["ticker"]
                      and m["dir"] == di and m["t"].date() == t.date()
                      and t - m["from"] < timedelta(minutes=same_move_min)), None)
        if first is not None:
            first["repeats"].append((t, kind, move_booked(r)))
            first["ids"].append(iid(r.get("id")))
            if move_booked(r):
                first["from"] = t
            continue
        tr = step(r, "trial")
        late = ts(tr.get("at")) if (tr.get("data") or {}).get("label") == "weak_reason" else None
        moves.append({"ticker": r["ticker"], "dir": di, "t": t, "from": t, "kind": kind,
                      "ids": [iid(r.get("id"))], "booked": move_booked(r), "got": d.after(t, di), "late": late,
                      "got_late": d.after(late, di) if late else {}, "repeats": []})
    w("")
    w("**Confirmed moves with no passing reason — the stock afterwards, in the move's "
      "direction, from the pass that reached the tier.** This is where a rule that needs "
      "no news would enter. One row per move; a handful of rows is an anecdote, not a "
      "rate. \"Booked\" is a test-ledger trade opened on the move (by its first item or a "
      "repeat) — not a closed trade: a bar counted in closed trades is read from the "
      "ledgers' own totals, not from this table.")
    if skipped:
        w("")
        w(f"Left out: {skipped} such item(s) with no saved bars or no saved pass.")
    w("")
    if not moves:
        w("None stored in this range.")
        return L
    groups: dict[str, list[dict]] = defaultdict(list)
    for m in moves:
        groups[m["kind"]].append(m)
    any_booked = lambda m: m["booked"] or any(b for _, _, b in m["repeats"])    # noqa: E731
    w("| case | moves | of them booked | repeat items (not counted) | median +15 | median +30 | "
      "in the move's direction at +30 | no +30 price (session ended) |")
    w("|---|---|---|---|---|---|---|---|")
    known = ("weak reason", "no reason", "weak reason, stock only", "no reason, stock only")
    for kind in (*known, *sorted(k for k in groups if k not in known)):
        xs = groups.get(kind, [])
        r30 = [m["got"].get(30) for m in xs if m["got"].get(30) is not None]
        w(f"| {kind} | {len(xs)} | {sum(1 for m in xs if any_booked(m))} | "
          f"{sum(len(m['repeats']) for m in xs)} | {sp(med([m['got'].get(15) for m in xs]))} | "
          f"{sp(med(r30))} | {rate(sum(1 for x in r30 if x > 0), len(r30))} | "
          f"{len(xs) - len(r30)} |")
    w("")
    w("| day | tier pass | ticker | dir | case | booked | same move again | "
      "from the tier pass: +15 / +30 | from the trial (after the search): +15 / +30 |")
    w("|---|---|---|---|---|---|---|---|---|")
    for m in moves[:200]:
        t, late = m["t"], m["late"]
        again = ", ".join(f"{hm(x)} {k}{' (booked)' if b else ''}" for x, k, b in m["repeats"]) or "–"
        w(f"| {t.date()} | {hm(t)} | {m['ticker']} | {m['dir']} | {m['kind']} | "
          f"{'yes' if any_booked(m) else 'no'} | {again} | "
          f"{' / '.join(sp(m['got'].get(x)) for x in AFTER)} | "
          + (f"{round((late - t).total_seconds())} s later: "
             f"{' / '.join(sp(m['got_late'].get(x)) for x in AFTER)}" if late else "–") + " |")
    # ---- the bar (§18.31): moves with a closed test trade, once each ----
    w("")
    if trades is None:
        w("**The bar.** The test ledgers were not read: no count of moves with a closed "
          "trade here.")
        return L
    by_item: dict[str, list[dict]] = defaultdict(list)
    mine_all = [t for t in trades if t.get("account_key") in BAR_LEDGERS]
    for t in mine_all:
        by_item[iid((js(t.get("tca"), {}) or {}).get("item_id"))].append(t)
    counted, still_open, unsaved, used = [], 0, 0, set()
    for m in moves:
        mine = [t for i in m["ids"] for t in by_item.get(i, [])]
        used.update(id(t) for t in mine)
        if m["kind"] not in BAR_KINDS:
            continue
        got = first_closed(mine)
        if got is not None:
            counted.append((m, got))
        elif any(is_closed(t) for t in mine):
            unsaved += 1
        elif mine:
            still_open += 1
    res = [net_pct(t) for _, t in counted]
    w(f"**The bar (§18.31): {len(counted)} of {BAR_MOVES} moves with a closed test trade**, "
      "one move counted once (its first closed trade when it booked in both ledgers). "
      + (f"Average result {statistics.fmean(res):+.1f}% of the premium paid, after the "
         "spread and fees (the ledger's saved net result); profitable "
         f"{rate(sum(1 for x in res if x > 0), len(res))}. " if res else "")
      + (f"{still_open} more with a trade still open. " if still_open else "")
      + (f"{unsaved} more closed with no saved net result — not counted. " if unsaved else "")
      + ("Below the count: nothing is judged yet." if len(counted) < BAR_MOVES else
         "The count is reached: the two numbers go to the owner."))
    for m, t in counted[:60]:
        w(f"- {m['t'].date()} {hm(m['t'])} {m['ticker']} {m['dir']} ({m['kind']}): "
          f"{net_pct(t):+.1f}% in {t.get('account_key')}; stock from "
          f"the tier pass {' / '.join(sp(m['got'].get(x)) for x in AFTER)}")
    lost = [t for t in mine_all if is_closed(t) and id(t) not in used]
    if lost:
        w("")
        w(f"**{len(lost)} closed trade(s) in these ledgers matched no counted move** (its "
          "item is outside the range, or has no saved bars or pass) — not in the count: "
          + ", ".join(f"{t.get('ticker')} opened {str(t.get('opened_at'))[:16]}" for t in lost[:30])
          + ".")
    return L


def other(d: str) -> str:
    return "down" if d == "up" else "up"


async def closes(d0: date, d1: date) -> tuple[dict[date, datetime], list[date]]:
    """Each day's regular close from the market calendar → (closes, days not read)."""
    from app.config import get_settings
    from app.path_a.loop import TradingCalendar
    from app.path_a.settings import DEFAULTS
    from app.tradier_client import TradierClient
    st = get_settings()
    client = TradierClient(st.tradier_base_url, st.active_tradier_token)
    cal = TradingCalendar(client)
    out: dict[date, datetime] = {}
    unread: list[date] = []
    d = d0
    try:
        while d <= d1:
            sess = await cal.session(d, DEFAULTS)
            if sess.trading and sess.close is not None:
                out[d] = sess.close
                if sess.source != "calendar":
                    unread.append(d)
            d += timedelta(days=1)
    finally:
        aclose = getattr(client, "aclose", None) or getattr(client, "close", None)
        if aclose is not None:
            await aclose()
    return out, unread


# ---------------------------------------------------------------- the report --

async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--since", required=True, help="first ET day, YYYY-MM-DD")
    ap.add_argument("--until", default=None, help="last ET day (default: today)")
    ap.add_argument("--out", default=None, help="write the report here (default: print)")
    a = ap.parse_args()
    d0 = date.fromisoformat(a.since)
    d1 = date.fromisoformat(a.until) if a.until else datetime.now(ET).date()

    s, warns, src = await LS.load()
    L: list[str] = []
    w = L.append
    w(f"# Headlines and volume surges, replayed — {d0} … {d1}")
    w("")
    lead_at = len(L)                      # the one-line summary goes here, once counted
    w("Read-only. Finished bars only (live also sees the unfinished bar: timing can be off "
      "by about a minute).")
    w("")
    bx, bm = big_thresholds(s)
    px, pm = big_thresholds(s, True)
    w(f"Settings in force ({src}): surge ≥ {s.volume_surge_x:g}× and ≥ {s.move_min_pct:g}% · "
      f"big ≥ {bx:g}× and ≥ {bm:g}% · read passes at |sentiment| ≥ {s.min_sentiment:g}, "
      f"materiality ≥ {s.min_materiality:g} · window {s.confirm_window_s:g} s.")
    for x in warns:
        w(f"- settings warning: {x}")

    span = {"day": f"gte.{d0}", "and": f"(day.lte.{d1})"}
    items = await read_all("pa_listen_items", "*", span, "heard_at.asc,id.asc")
    mrows = await read_all("pa_minute_data", "ticker,day,bars,options", span,
                           "day.asc,ticker.asc", page=20)
    close_of, unread = await closes(d0, d1)
    if unread:
        w(f"\n**Market calendar not read for {', '.join(str(x) for x in unread)}: a 16:00 "
          "close is assumed there. On a half day the afternoon numbers are then wrong.**")
    early = {d: c for d, c in close_of.items() if c.time() < time(16, 0)}
    if early:
        w("\nEarly close: " + ", ".join(f"{d} at {c:%H:%M}" for d, c in sorted(early.items()))
          + " — nothing after it is counted as regular session.")
    days: dict[tuple[str, date], Day] = {}
    for r in mrows:
        dd = date.fromisoformat(str(r["day"]))
        d = Day(r["ticker"], dd, js(r.get("bars"), []), js(r.get("options"), []),
                close_of.get(dd))
        if len(d.bars) >= 30:
            days[(d.ticker, d.day)] = d

    def day_of(r: dict) -> Optional[Day]:
        return days.get((r["ticker"], ts(r["heard_at"]).date()))

    have = sorted({k[1] for k in days})
    w("")
    w(f"Stored: {len(items)} items; minute bars for {len(days)} ticker-days on "
      f"{len(have)} day(s): {', '.join(str(x) for x in have) or 'none'}.")
    gone = Counter((ts(r["heard_at"]).date(), r["ticker"]) for r in items
                   if r.get("ticker") not in (None, "", "*") and day_of(r) is None)
    if gone:
        w("")
        w("Items on ticker-days with no saved bars (not replayed): "
          + ", ".join(f"{t} {d:%m-%d} ({n})" for (d, t), n in sorted(gone.items())) + ".")
    if not days:
        w("\nNo minute bars in this range — nothing to replay.")
        return _finish(L, a.out)

    # ---- 0. does the replay reproduce the past? -------------------------------
    w("\n## 0. Does the replay reproduce the past?")
    w("")
    w("**The stock test.** Each stored item with a saved stock step, replayed on the same "
      "bars the live check had (the saved step records how many). Live's last bar was "
      "usually still forming; the archive holds it finished. So two readings: \"as live "
      "saw it\" puts the saved last price (and volume, when the forming bar was the "
      "biggest) back on that bar; \"finished bars\" leaves the archive as it is.")
    n0 = exact = fin_same = nobars = forming = 0
    base_n = base_same = vol_n = vol_same = 0
    odd: list[str] = []
    flips: list[str] = []
    for r in items:
        st = step(r, "stock")
        data = st.get("data") or {}
        if "ref_close" not in data or "post_bars" not in data or st.get("ok") is None:
            continue
        d = day_of(r)
        direction = r.get("direction") or verdict(r).get("direction")
        if d is None or direction not in ("up", "down"):
            nobars += 1
            continue
        since = since_of(r)
        floor = since.replace(second=0, microsecond=0)
        pre = [b for b in d.bars if b.ts < floor]
        post = [b for b in d.bars if b.ts >= floor][: int(data["post_bars"])]
        if not pre or not post:
            nobars += 1
            continue
        n0 += 1
        args = (since, direction, s.volume_surge_x, s.move_min_pct)
        kw = {"min_regular": int(s.min_regular_bars)}
        ok_f, why_f, got_f = stock_confirms(pre + post, *args, **kw)
        last = post[-1]
        was_forming = abs(last.close - float(data.get("last_close") or last.close)) > 0.0051
        seen = replace(last, close=float(data.get("last_close") or last.close),
                       volume=min(last.volume, int(data.get("max_vol") or last.volume)))
        ok_l, why_l, got = stock_confirms(pre + post[:-1] + [seen], *args, **kw)
        forming += 1 if was_forming else 0
        if data.get("baseline_vol") is not None and got_f.get("baseline_vol") is not None:
            base_n += 1
            base_same += 1 if abs(float(got_f["baseline_vol"]) - float(data["baseline_vol"])) < 0.51 else 0
        if data.get("max_vol") is not None and got_f.get("max_vol") is not None:
            vol_n += 1
            vol_same += 1 if int(got_f["max_vol"]) == int(data["max_vol"]) else 0
        tag = f"{d.day} {hm(ts(r['heard_at']))} {r['ticker']} {r['platform']} {direction}"
        same_live = (bool(ok_l) == bool(st.get("ok"))
                     and abs(float(got.get("ref_close") or 0) - float(data["ref_close"])) < 0.0051
                     and abs(float(got.get("move_pct") or 0) - float(data.get("move_pct") or 0)) < 0.0051)
        if same_live:
            exact += 1
        else:
            odd.append(f"- {tag}: saved {'pass' if st.get('ok') else 'fail'} "
                       f"({str(st.get('reason'))[:70]}) · replay {'pass' if ok_l else 'fail'} "
                       f"({why_l[:70]})")
        if bool(ok_f) == bool(st.get("ok")):
            fin_same += 1
        else:
            flips.append(f"- {tag}: live {'pass' if st.get('ok') else 'fail'} at "
                         f"{float(data.get('move_pct') or 0):+.2f}% · the finished bar "
                         f"{'passes' if ok_f else 'fails'} ({why_f[:50]})")
    w("")
    w(f"- as live saw it — same answer, same price base, same move: **{rate(exact, n0)}** "
      "(the last price is given, so this proves the price base and the rule, not the bars)")
    w(f"- from the archive alone — the volume baseline equals the saved one in "
      f"{rate(base_same, base_n)}; the biggest bar's volume, finished, in {rate(vol_same, vol_n)}")
    w(f"- finished bars — same answer: {rate(fin_same, n0)} (the last bar was still forming "
      f"in {forming} of {n0})")
    w(f"- not replayable (no bars that day, or no direction): {nobars}")
    w("- NOT proven here: the minute of a first pass — the number of bars each check saw "
      "is taken from the saved step, not derived.")
    if odd:
        w("- NOT reproduced (unexplained — do not trust the rest until these are):")
        L.extend(odd[:40])
    if flips:
        w("- accuracy note — answers the forming bar decided (on the finished bar the same "
          "check says the opposite; the `strong` tier can rest on an unfinished bar, the "
          "\"big\" rule uses finished bars only):")
        L.extend(flips[:40])

    w("")
    w("**The options test.** Each saved options answer, recomputed from the two archived "
      "readings live compared. The archive keeps 3 strikes a side, live compares up to 6 — "
      "so the archive's answer is an approximation, used below only where live saved none.")
    o_n = o_same = o_missing = 0
    o_diff: list[str] = []
    for r in items:
        o = step(r, "options")
        od = o.get("data") or {}
        if not od.get("base_at") or not od.get("now_at"):
            continue
        d = day_of(r)
        direction = r.get("direction") or verdict(r).get("direction")
        base = d.snap_at(ts(od["base_at"])) if d else None
        now = d.snap_at(ts(od["now_at"])) if d else None
        if base is None or now is None or direction not in ("up", "down"):
            o_missing += 1
            continue
        o_n += 1
        ok, why, _ = options_confirms(base, now, direction)
        if bool(ok) == (o.get("ok") is True):
            o_same += 1
        else:
            o_diff.append(f"- {d.day} {hm(ts(r['heard_at']))} {r['ticker']} {direction}: live "
                          f"{'confirm' if o.get('ok') is True else 'neutral'} "
                          f"({str(o.get('reason'))[:55]}) · archive "
                          f"{'confirm' if ok else 'neutral'} ({why[:55]})")
    w("")
    w(f"- same answer on the same two readings: **{rate(o_same, o_n)}**; readings not in "
      f"the archive: {o_missing}")
    L.extend(o_diff[:40])

    # ---- 1. headlines ---------------------------------------------------------
    heads = [r for r in items if is_news(r) and directed(r) and day_of(r) is not None
             and day_of(r).regular(since_of(r))]
    heads = one_per_story(heads)
    all_heads = [r for r in items if is_news(r) and directed(r)]
    grp_of = lambda r: "passed" if passed(r, s) else "weak"                         # noqa: E731
    rows_per_post = Counter((grp_of(r), post_of(r)) for r in heads)
    wt = lambda r: 1.0 / rows_per_post[(grp_of(r), post_of(r))]                     # noqa: E731
    posts = {g: {post_of(r) for r in heads if grp_of(r) == g} for g in ("passed", "weak")}
    w("\n## 1. Headlines the read found relevant, with a direction")
    w("")
    w(f"{len(heads)} ticker rows from {len({post_of(r) for r in heads})} posts, in regular "
      f"hours with bars (posts of one story inside {SAME_STORY_MIN} min count once): "
      f"{sum(1 for r in heads if passed(r, s))} rows from {len(posts['passed'])} posts passed "
      f"the read; {sum(1 for r in heads if not passed(r, s))} rows from {len(posts['weak'])} "
      "posts were weak (the comparison group). One post on several tickers is one event: "
      "the rates below weigh each post once.")
    w("")
    w("| day | time | ticker | dir | read | move in the 30 min before | last surge before (with / against) "
      "| first pass ≤5 / ≤15 / ≤30 (with) | against | from the pass: +15 / +30 | from the headline: +30 |")
    w("|---|---|---|---|---|---|---|---|---|---|---|")
    hstats: dict[str, Counter] = {"passed": Counter(), "weak": Counter()}
    res_after: dict[str, list] = defaultdict(list)
    cut_short: Counter = Counter()
    for r in heads:
        d = day_of(r)
        v = verdict(r)
        di = v["direction"]
        t, heard = since_of(r), ts(r["heard_at"])
        k = 1.0 if di == "up" else -1.0
        grp = grp_of(r)
        made = pct(d.close_at(t - timedelta(minutes=30)), d.close_at(t), k)
        sg = d.surges(s)
        b_with = next((x for x in reversed(sg) if x["end"] <= t and x["dir"] == di), None)
        b_agst = next((x for x in reversed(sg) if x["end"] <= t and x["dir"] != di), None)
        fmt = lambda x: f"{hm(x['end'])} {x['x']:g}× ({round((t - x['end']).total_seconds() / 60)} min)" if x else "–"   # noqa: E731
        fits = [d.has_window(heard, W) for W in WINDOWS]
        fw = [d.first_pass(t, di, W, s, heard) if ok else None for W, ok in zip(WINDOWS, fits)]
        fa = [d.first_pass(t, other(di), W, s, heard) if ok else None for W, ok in zip(WINDOWS, fits)]
        for W, ok, x, y in zip(WINDOWS, fits, fw, fa):
            if not ok:
                cut_short[W] += 1
                continue
            hstats[grp][f"n{W}"] += wt(r)
            hstats[grp][f"with{W}"] += wt(r) if x else 0
            hstats[grp][f"against{W}"] += wt(r) if y else 0
        aft = ""
        if fw[-1]:
            when = heard.replace(second=0, microsecond=0) + timedelta(minutes=fw[-1])
            got = d.after(when, di)
            aft = " / ".join(sp(got.get(m)) for m in AFTER)
            res_after[grp].append(got.get(30))
        h30 = pct(d.close_at(t), d.close_at(t + timedelta(minutes=30)), k)
        cell = lambda xs: " / ".join("n/a" if not ok else (f"+{x} min" if x else "no")   # noqa: E731
                                     for x, ok in zip(xs, fits))
        w(f"| {d.day} | {hm(t)} | {r['ticker']} | {di} | {grp} {float(v.get('sentiment') or 0):+.1f}/"
          f"{float(v.get('materiality') or 0):.1f} | {sp(made)} | "
          f"{fmt(b_with)} / {fmt(b_agst)} | {cell(fw)} | {cell(fa)} | {aft or '–'} | {sp(h30)} |")
    w("")
    w("\"with\" = the stock test passes in the headline's direction; \"against\" = in the "
      "opposite direction; \"n/a\" = the session closed before that window ended, so it "
      "is not counted (" + ", ".join(f"≤{W} min: {cut_short[W]} left out" for W in WINDOWS)
      + "). \"Move in the 30 min before\" is signed in the headline's direction: a large "
      "positive number means the move was already made when we heard it.")

    # ---- 2. the control -------------------------------------------------------
    w("\n## 2. Is a longer window better than chance?")
    w("")
    w("The same first-pass test at every eligible minute of the same ticker, on every "
      "stored day: its own 30 minutes end before any relevant headline or it starts ≥ "
      f"{CONTROL_CLEAR_AFTER} min after one, within {CONTROL_TOD_MIN} min of the headline's "
      "time of day, in both directions. Minutes near a surge are not excluded. Both sides "
      "leave out a window the close cuts short.")
    heads_by_td: dict[tuple, list[datetime]] = defaultdict(list)
    for r in all_heads:
        heads_by_td[(r["ticker"], ts(r["heard_at"]).date())].append(since_of(r))

    def eligible(d: Day, tod: time) -> list[datetime]:
        hs = heads_by_td.get((d.ticker, d.day), [])
        out = []
        for b in d.bars:
            m = b.ts
            if not d.regular(m, d.close - timedelta(minutes=max(WINDOWS))):
                continue
            mins = abs((m.hour * 60 + m.minute) - (tod.hour * 60 + tod.minute))
            if mins > CONTROL_TOD_MIN:
                continue
            if all(m + timedelta(minutes=30) <= h or m >= h + timedelta(minutes=CONTROL_CLEAR_AFTER)
                   for h in hs):
                out.append(m)
        return out

    ctl: dict[str, Counter] = {"passed": Counter(), "weak": Counter()}
    ctl_days: dict[str, set] = {"passed": set(), "weak": set()}
    ctl_indep: Counter = Counter()
    ctl_after: dict[str, list] = defaultdict(list)
    for r in heads:
        d = day_of(r)
        di = verdict(r)["direction"]
        t, heard = since_of(r), ts(r["heard_at"])
        grp = grp_of(r)
        pool = [(od, m) for (tk, _), od in sorted(days.items(), key=lambda kv: kv[0][1])
                if tk == d.ticker for m in eligible(od, t.time())]
        if not pool:
            continue
        c = Counter()
        for od, m in pool:
            for W in WINDOWS:
                x = od.first_pass(m, di, W, s)
                c[f"with{W}"] += 1 if x else 0
                c[f"against{W}"] += 1 if od.first_pass(m, other(di), W, s) else 0
                if W == max(WINDOWS) and x:
                    ctl_after[grp].append(od.after(m + timedelta(minutes=x), di).get(30))
        by_day: dict[date, list[datetime]] = defaultdict(list)
        for od, m in pool:
            by_day[od.day].append(m)
        ctl_days[grp].update((d.ticker, dd) for dd in by_day)
        ctl_indep[grp] += wt(r) * sum(independent(ms) for ms in by_day.values())
        for W in WINDOWS:
            if not d.has_window(heard, W):
                continue
            ctl[grp][f"n{W}"] += wt(r)
            ctl[grp][f"with{W}"] += wt(r) * c[f"with{W}"] / len(pool)
            ctl[grp][f"against{W}"] += wt(r) * c[f"against{W}"] / len(pool)
    w("")
    w("| group | window | posts counted | headlines: with | against | control: with | against | "
      "headlines (with − against) | control (with − against) |")
    w("|---|---|---|---|---|---|---|---|---|")
    p = lambda x: "–" if x is None else f"{100 * x:.0f}%"                             # noqa: E731
    for grp in ("passed", "weak"):
        for W in WINDOWS:
            n, cn = hstats[grp][f"n{W}"], ctl[grp][f"n{W}"]
            if not n:
                continue
            hw, ha = hstats[grp][f"with{W}"] / n, hstats[grp][f"against{W}"] / n
            cw = ctl[grp][f"with{W}"] / cn if cn else None
            ca = ctl[grp][f"against{W}"] / cn if cn else None
            w(f"| {grp} | ≤ {W} min | {n:g} | {p(hw)} | {p(ha)} | {p(cw)} | {p(ca)} | "
              f"{100 * (hw - ha):+.0f} pts | "
              f"{'–' if cw is None else f'{100 * (cw - ca):+.0f} pts'} |")
    w("")
    for grp in ("passed", "weak"):
        w(f"- {grp}: the control rests on about {ctl_indep[grp]:.0f} windows that do not "
          f"overlap, from {len(ctl_days[grp])} ticker-days — that, not the number of minutes, "
          f"is its sample size. Price 30 min after a pass inside 30 min: headlines median "
          f"{sp(med(res_after[grp]))} (n {len([x for x in res_after[grp] if x is not None])}), "
          f"control median {sp(med(ctl_after[grp]))} (overlapping minutes).")

    # ---- 3. surges ------------------------------------------------------------
    w("\n## 3. Surges, and the headlines around them")
    w("")
    w(f"Found on the bars with the tape ear's own rule; a run of surges in one direction "
      f"inside {SURGE_RUN_MIN} min counts once. A surge nearly always passes the stock test "
      "(it is close to the same rule), so that is not a filter. What live requires on top "
      "is a tier: the options confirm (`strong`), or the stricter \"big\" stock rule. "
      "Options: live's own saved answer where it checked that surge; otherwise the "
      "archive's, marked \"~\" with the reading's delay in minutes.")
    news_by_td: dict[tuple, list[dict]] = defaultdict(list)
    for r in all_heads:
        news_by_td[(r["ticker"], ts(r["heard_at"]).date())].append(r)
    tape_by_td: dict[tuple, list[dict]] = defaultdict(list)
    for r in items:
        if r.get("platform") == "tape":
            tape_by_td[(r["ticker"], ts(r["heard_at"]).date())].append(r)
    KEYS = ("with an earlier passing headline, same direction",
            "with an earlier headline (weak or opposite)", "no earlier headline")
    groups: dict[tuple[str, str], list] = defaultdict(list)
    counts = Counter()
    delays: list[float] = []
    rows_out: list[str] = []
    for (tk, dd), d in sorted(days.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        last: dict[str, datetime] = {}
        for g in d.surges(s):
            if not d.regular(g["end"]):
                continue
            prev = last.get(g["dir"])
            last[g["dir"]] = g["end"]
            if prev is not None and g["end"] - prev <= timedelta(minutes=SURGE_RUN_MIN):
                continue
            counts["surges"] += 1
            di, end = g["dir"], g["end"]
            q = d.first_pass(g["from"], di, 5, s)
            if not q:
                continue
            counts["stock"] += 1
            when = g["from"].replace(second=0, microsecond=0) + timedelta(minutes=q)
            big = False
            for kk in range(0, 4):
                ok, _, _ = big_confirm(d.upto(when + timedelta(minutes=kk)), g["from"], di,
                                       when + timedelta(minutes=kk), volume_x=bx,
                                       move_pct=bm, pre_volume_x=px, pre_move_pct=pm,
                                       min_shares=s.big_min_shares,
                                       min_dollars=s.big_min_dollars,
                                       min_regular=int(s.min_regular_bars))
                big = big or ok
            mine = next((r for r in tape_by_td.get((tk, dd), [])
                         if (r.get("direction") or di) == di
                         and abs((since_of(r) - g["from"]).total_seconds()) <= ITEM_MATCH_MIN * 60), None)
            opt = saved_options(mine) if mine else None
            if opt is None:
                a_opt, delay = d.options(g["from"], end, di)
                if delay is not None:
                    delays.append(delay)
                opt_txt = a_opt if a_opt == "no reading" else f"~{a_opt} ({delay:g})"
                counts[f"opt_~{a_opt}" if a_opt != "no reading" else "opt_none"] += 1
                confirm = False            # an approximate answer never makes a tier …
                maybe = a_opt == "confirm"
                veto = a_opt == "contradict"   # … but it does block one, as live's veto does
            else:
                opt_txt, confirm, maybe, veto = opt, opt == "confirm", False, opt == "contradict"
                counts[f"opt_{opt}"] += 1
            big = big and not veto
            tier = ("vetoed" if veto else "options" if confirm else "big" if big
                    else "~options" if maybe else "–")
            ns = news_by_td.get((tk, dd), [])
            earlier = [n for n in ns if since_of(n) <= end]
            e_same_pass = next((n for n in reversed(earlier)
                                if verdict(n)["direction"] == di and passed(n, s)), None)
            e_any = earlier[-1] if earlier else None
            later = next((n for n in ns if since_of(n) > end), None)
            got = d.after(end, di)
            key = KEYS[0] if e_same_pass else (KEYS[1] if e_any else KEYS[2])
            groups[("all", key)].append(got)
            if confirm or big:
                counts["tier"] += 1
                groups[("tier", key)].append(got)
            age = (f"{round((end - since_of(e_same_pass)).total_seconds() / 60)} min"
                   if e_same_pass else "–")
            desc = lambda n: (f"{hm(since_of(n))} {verdict(n)['direction']} "                # noqa: E731
                              f"{'passed' if passed(n, s) else 'weak'}") if n else "–"
            rows_out.append(
                f"| {dd} | {hm(end)} | {tk} | {di} | {g['x']:g}× {g['ret']:+.2f}% | "
                f"{tier} | {opt_txt} | {desc(e_any)} | {age} | {desc(later)} | "
                f"{' / '.join(sp(got.get(m)) for m in AFTER)} |")
    w("")
    w(f"- surges: {counts['surges']}; pass the stock test: {counts['stock']}; reach a live "
      f"tier: **{counts['tier']}** (options confirmed or \"big\")")
    w(f"- options — live's saved answer: confirm {counts['opt_confirm']}, contradict "
      f"{counts['opt_contradict']}, neutral {counts['opt_neutral']}; archive only "
      f"(approximate): confirm {counts['opt_~confirm']}, contradict "
      f"{counts['opt_~contradict']}, neutral {counts['opt_~neutral']}; no reading "
      f"{counts['opt_none']}. Options that contradict the move block a tier, as live's veto does"
      + (f". Archive readings were a median {statistics.median(delays):.1f} min after the "
         f"surge, {sum(1 for x in delays if x > 3)} of {len(delays)} more than 3 min (live "
         "reads within about a minute)." if delays else ""))
    for label, title in (("tier", "Surges that reach a live tier"), ("all", "All surges that pass the stock test")):
        w("")
        w(f"{title} — what the price did next, by what we had heard before:")
        w("")
        w("| before the surge | n | median +15 | median +30 | in the surge's direction at +30 | no +30 price (session ended) |")
        w("|---|---|---|---|---|---|")
        for key in KEYS:
            xs = groups.get((label, key), [])
            r30 = [x.get(30) for x in xs if x.get(30) is not None]
            w(f"| {key} | {len(xs)} | {sp(med([x.get(15) for x in xs]))} | {sp(med(r30))} | "
              f"{rate(sum(1 for x in r30 if x > 0), len(r30))} | {len(xs) - len(r30)} |")
    if rows_out:
        w("")
        w("| day | time | ticker | dir | surge | tier | options | last headline before | "
          "age of the passing one | next headline | after: +15 / +30 |")
        w("|---|---|---|---|---|---|---|---|---|---|---|")
        L.extend(rows_out[:300])

    # ---- 4. what the stored items say ----------------------------------------
    w("\n## 4. What the stored items say")
    rep = []
    for r in items:
        if r.get("platform") != "tape" or r.get("outcome") != "repeat":
            continue
        t = ts(r["heard_at"])
        prior = [n for n in all_heads if n["ticker"] == r["ticker"]
                 and ts(n["heard_at"]).date() == t.date() and ts(n["heard_at"]) < t]
        n = prior[-1] if prior else None
        rep.append(f"- {t.date()} {hm(t)} {r['ticker']}: surge ended \"repeat\"; the headline "
                   f"before it: " + (f"{hm(ts(n['heard_at']))} {verdict(n)['direction']} "
                                     f"{'passed' if passed(n, s) else 'weak'}, ended "
                                     f"{n.get('outcome')}, "
                                     f"{round((t - ts(n['heard_at'])).total_seconds() / 60)} min earlier"
                                     if n else "none stored"))
    w("")
    w(f"Surges ended \"repeat — already explained by today's story\": {len(rep)}")
    L.extend(rep[:40])
    nor = []
    for r in items:
        if r.get("platform") != "tape" or "no public reason" not in str(step(r, "decision").get("reason")):
            continue
        t = ts(r["heard_at"])
        di = r.get("direction")
        prior = [n for n in all_heads if n["ticker"] == r["ticker"]
                 and ts(n["heard_at"]).date() == t.date() and ts(n["heard_at"]) < t
                 and verdict(n)["direction"] == di and passed(n, s)]
        n = prior[-1] if prior else None
        nor.append(f"- {t.date()} {hm(t)} {r['ticker']} {di}: " + (
            f"a passing headline of ours {round((t - ts(n['heard_at'])).total_seconds() / 60)} "
            "min earlier, same direction" if n else "no passing headline of ours that day"))
    w("")
    w(f"Moves confirmed by stock and options that ended \"no public reason found\": {len(nor)}")
    L.extend(nor[:40])

    L.extend(trial_section(items, day_of, float(s.same_move_min), await read_ledgers(d0)))

    n_pass, n_all = len(posts["passed"]), len({post_of(r) for r in heads})
    lead = (f"**{n_pass} passing post(s) and {n_all} relevant posts in regular hours, over "
            f"{len(have)} trading day(s) with bars"
            + (" — too few to change a rule.**" if n_pass < FEW_POSTS else ".**"))
    L[lead_at:lead_at] = [lead, ""]
    return _finish(L, a.out)


def _finish(lines: list[str], out: Optional[str]) -> int:
    text = "\n".join(lines) + "\n"
    if out:
        Path(out).write_text(text)
        print(f"report written: {out} ({len(lines)} lines)")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
