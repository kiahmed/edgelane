"""The News tab's decision path, reason sentence and price chart (spec §18.15).

One flow row (``models.item_row``) → seven nodes a user can read:

    heard · fresh · relevant · material · stock · options · trade

Each node is ``{key, state, value, why}`` with ``state`` one of ``passed`` /
``stopped`` / ``neutral`` (looked, did not block) / ``checking`` (being checked now)
/ ``not_reached``. ``value`` is a short figure ("4 s", "0.6 · down", "+0.31%");
``why`` is our own plain sentence. Step reasons are never passed through — they
carry thresholds, model output and exception text — only numbers read from step
data are, so nothing internal or third-party reaches a user.

The chart is the price around the moment we heard it, from the tape's cached
1-min bars (no Tradier call); after a restart it falls back to the grader's saved
follow-up prices. Pure functions: no I/O.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
NODES = ("heard", "fresh", "relevant", "material", "stock", "options", "trade")
LABEL = {"heard": "Heard", "fresh": "Fresh", "relevant": "Relevant", "material": "Material",
         "stock": "Stock", "options": "Options", "trade": "Trade"}
MARKET = frozenset({"tape", "options"})
CHART_BEFORE_MIN = 10
CHART_AFTER_MIN = 20
CHART_MIN_POINTS = 3
BOOKING_STALE_MIN = 3

PASSED, STOPPED, NEUTRAL, CHECKING, NOT_REACHED = (
    "passed", "stopped", "neutral", "checking", "not_reached")


# ------------------------------------------------------------------ helpers --

def parse_iso(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v
    if not isinstance(v, str) or not v:
        return None
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else None


def hhmm(t: Optional[datetime]) -> str:
    """"12:03 PM" in ET ("" for None)."""
    if t is None:
        return ""
    e = t.astimezone(ET)
    return f"{e.hour % 12 or 12}:{e.minute:02d} {'AM' if e.hour < 12 else 'PM'}"


def _f(v: Any) -> Optional[float]:
    try:
        return None if v is None or isinstance(v, bool) else float(v)
    except (TypeError, ValueError):
        return None


def _steps(row: dict) -> dict[str, dict]:
    """name → the LAST step of that name (a re-check replaces the earlier one)."""
    out: dict[str, dict] = {}
    for s in row.get("steps") or []:
        if isinstance(s, dict) and s.get("name"):
            out[str(s["name"])] = s
    return out


def _data(st: Optional[dict]) -> dict:
    d = (st or {}).get("data")
    return d if isinstance(d, dict) else {}


def _reason(st: Optional[dict]) -> str:
    return str((st or {}).get("reason") or "").lower()


def _secs(s: Optional[float]) -> str:
    if s is None or s < 0:
        return ""
    if s < 90:
        return f"{round(s)} s"
    if s < 5400:
        return f"{round(s / 60)} min"
    return f"{s / 3600:.1f} h"


def _pct(v: Optional[float], nd: int = 2) -> str:
    if v is None:
        return ""
    return f"{'+' if v >= 0 else '−'}{abs(v):.{nd}f}%"


_CRASH = re.compile(r"\b[A-Z][A-Za-z]*(Error|Exception|Timeout)\b|traceback|exception", re.I)


def _is_crash(reason: str) -> bool:
    """A step that failed on our side (an exception name in its reason), not a market
    verdict (review batch 11 LOW 1)."""
    return bool(_CRASH.search(reason or ""))


def _node(key: str, state: Optional[str], value: str = "", why: str = "") -> dict:
    return {"key": key, "state": state, "value": value, "why": why}


def _dir_word(d: Optional[str]) -> str:
    return "down" if d == "down" else "up" if d == "up" else ""


# -------------------------------------------------------------- the nodes --

def _heard(row: dict) -> dict:
    lead = _f((row.get("grading") or {}).get("lead_s") if isinstance(row.get("grading"), dict)
              else None)
    if lead is None:
        pub, heard = parse_iso(row.get("published_at")), parse_iso(row.get("heard_at"))
        lead = (heard - pub).total_seconds() if pub and heard else None
    if row.get("platform") in MARKET:
        return _node("heard", PASSED, "live", "Seen on the tape as it happened.")
    if lead is None:
        return _node("heard", PASSED, "", "Heard — the source gave no publish time.")
    lead = max(0.0, lead)
    return _node("heard", PASSED, _secs(lead), f"Heard {_secs(lead)} after it was published.")


def _fresh_relevant(row: dict, st: dict[str, dict], gist_of: dict) -> tuple[dict, Optional[dict]]:
    """The filter step → (fresh, relevant-if-the-filter-decided-it)."""
    f = st.get("filter")
    if f is None:
        return _node("fresh", None), None
    age = _f(_data(f).get("age_min"))
    age_v = f"{age:.1f} min" if age is not None and age < 10 else \
        f"{round(age)} min" if age is not None else ""
    r = _reason(f)
    if f.get("ok") is True:
        return _node("fresh", PASSED, age_v, "New enough to act on."), None
    if r.startswith("stale"):
        return (_node("fresh", STOPPED, age_v,
                      f"Already {age_v or 'too'} old when it reached us — too late to act on."),
                None)
    fresh = _node("fresh", PASSED, age_v, "New enough to act on.")
    if r.startswith("empty"):
        return _node("fresh", STOPPED, "", "Nothing to read."), None
    if r.startswith("move already explained") or r.startswith("repeat"):
        ref = gist_of.get(_data(f).get("repeat_of"))
        why = "Same story as earlier today" + (f": {ref}" if ref else "") + " — not counted again."
        if row.get("platform") in MARKET:
            why = "This move is already explained by today's story — not counted again."
        return fresh, _node("relevant", STOPPED, "repeat", why)
    return fresh, _node("relevant", STOPPED, "chatter",
                        "Too thin to read — a short reply or a link with no news.")


def _verdict_text(r: str, ticker: str) -> Optional[tuple[str, str, str]]:
    """A failed judge / verdict reason → (node key, value, our sentence); None when it
    is not one of the read's own fails (an error)."""
    if "not relevant" in r:
        return "relevant", "off-topic", f"Not about {ticker}."
    if "not new" in r:
        return "relevant", "repeat", "Old news — the same story was out earlier."
    if "materiality" in r:
        return "material", "", "Judged not big enough to move the stock."
    if "direction" in r:
        return "material", "no direction", "No clear up or down for the stock."
    if "sentiment" in r:
        return "material", "mild", "Too mild to move the stock."
    return None


def _reads(row: dict, st: dict[str, dict], ticker: str) -> tuple[dict, dict]:
    """judge + verdict (news) or the why-search (tape / options) → relevant, material."""
    v = row.get("verdict") if isinstance(row.get("verdict"), dict) else {}
    m = _f(v.get("materiality"))
    d = _dir_word(v.get("direction") or row.get("direction"))
    mval = " · ".join(x for x in (f"{m:.1f}" if m is not None else "", d) if x)
    rel, mat = _node("relevant", None), _node("material", None)
    if row.get("platform") in MARKET:
        w = st.get("verdict")
        if w is None:
            return rel, mat
        if w.get("ok") is True:
            return (_node("relevant", PASSED, "reason found", "A public reason for the move was found."),
                    _node("material", PASSED, mval, "Big enough to explain the move."))
        wd = _data(w)
        if w.get("ok") is False and (row.get("outcome") == "error" or _is_crash(_reason(w))):
            return _node("relevant", STOPPED, "error", "The check failed — no call."), mat
        if w.get("ok") is None and wd.get("move_first"):   # volume watch: the move goes first
            return (_node("relevant", NEUTRAL, "move first",
                          "A volume move: the move is checked first, and a reason is "
                          "looked up only if it qualifies."),
                    _node("material", NEUTRAL, "", "Not looked up unless the move qualifies."))
        if w.get("ok") is False and wd.get("cutoff"):
            return (_node("relevant", STOPPED, "too late",
                          "Heard after the last time a trade can open today."), mat)
        if w.get("ok") is False and wd.get("fail") == "direction":
            return (_node("relevant", STOPPED, "other way",
                          "The reason found points the other way from the move."), mat)
        if w.get("ok") is False and wd.get("fail") == "no_direction":
            return (_node("relevant", PASSED, "reason found", "A public reason for the move was found."),
                    _node("material", STOPPED, "neither way",
                          "The reason found points neither up nor down."))
        if w.get("ok") is False and wd.get("fail") == "weak":
            return (_node("relevant", PASSED, "reason found", "A public reason for the move was found."),
                    _node("material", STOPPED, mval or "weak",
                          "The reason found is too weak to act on."))
        if w.get("ok") is None:                          # options lead: no reason yet, goes on
            return (_node("relevant", NEUTRAL, "no reason yet",
                          "No public reason yet — the options moved first."),
                    _node("material", NEUTRAL, "options lead", "Following the options, not a story."))
        if _data(w).get("searched") is False:
            return (_node("relevant", STOPPED, "not looked up",
                          "The reason for the move was not looked up today."), mat)
        return (_node("relevant", STOPPED, "no reason",
                      "No public reason found for the move (could be a fund trading)."), mat)
    j, vd = st.get("judge"), st.get("verdict")
    for s in (j, vd):
        if s is None:
            continue
        if s.get("ok") is False:
            hit = None if row.get("outcome") == "error" else _verdict_text(_reason(s), ticker)
            if hit is None:
                # (one read since 2026-12-24: with no judge step the read itself failed)
                key, val, why = ("relevant" if (s is j or j is None) else "material"), \
                    "error", "The news read failed — no call."
            else:
                key, val, why = hit
                val = val or mval or "weak"
            if key == "relevant":
                return _node("relevant", STOPPED, val, why), mat
            return (_node("relevant", PASSED, "new", f"About {ticker}, and new."),
                    _node("material", STOPPED, val, why))
        if s is j:
            rel = _node("relevant", PASSED, "new", f"About {ticker}, and new.")
    if vd is not None and vd.get("ok") is True:
        rel = _node("relevant", PASSED, "new", f"About {ticker}, and new.")
        mat = _node("material", PASSED, mval, "Big enough to move the stock" +
                    (f" — {d}." if d else "."))
    return rel, mat


def _stock(row: dict, st: dict[str, dict]) -> dict:
    s = st.get("stock")
    if s is None:
        return _node("stock", None)
    r, d = _reason(s), _data(s)
    move, x = _f(d.get("move_pct")), _f(d.get("surge_x"))
    val = _pct(move)                       # the volume multiple is in the sentence
    want = (row.get("verdict") or {}).get("direction") if isinstance(row.get("verdict"), dict) \
        else None
    want = want or row.get("direction")
    if r.startswith("session ended"):
        return _node("stock", STOPPED, "closed", "The market was shut — nothing is held overnight.")
    if s.get("ok") is False and (row.get("outcome") == "error" or _is_crash(r)):
        return _node("stock", STOPPED, "error", "The check failed — no call.")
    if s.get("ok") is True:
        return _node("stock", PASSED, val, "The stock moved with the news" +
                     (f" on {x:.1f}× normal volume." if x is not None else "."))
    if s.get("ok") is None:
        return _node("stock", NEUTRAL, val, "The stock read was not judged.")
    if "not enough bars" in r:
        return _node("stock", STOPPED, "no data", "Not enough trading before the news to judge.")
    if "no bars since" in r:
        return _node("stock", STOPPED, "no data", "No trading in the minutes after the news.")
    if "no direction" in r:
        return _node("stock", STOPPED, val, "No direction to check the stock against.")
    parts = []
    if move is not None and want in ("up", "down"):
        against = (move > 0) if want == "down" else (move < 0)
        if against:
            parts.append(f"the price {'rose' if move > 0 else 'fell'} {abs(move):.2f}% "
                         f"instead of {'falling' if want == 'down' else 'rising'}")
        elif "move" in r:
            parts.append(f"the price {'fell' if want == 'down' else 'rose'} only "
                         f"{abs(move):.2f}%, too little to confirm")
    if "volume" in r and x is not None:
        parts.append(f"volume stayed near normal ({x:.1f}×)")
    why = ("; ".join(parts) or "the stock did not confirm the news")
    return _node("stock", STOPPED, val, why[0].upper() + why[1:] + ".")


def _options(row: dict, st: dict[str, dict]) -> dict:
    o = st.get("options")
    if o is None:
        return _node("options", None)
    r, d = _reason(o), _data(o)
    if o.get("ok") is False and (row.get("outcome") == "error" or _is_crash(r)) \
            and not isinstance(d.get("contradict"), dict):
        return _node("options", STOPPED, "error", "The check failed — no call.")
    side = d.get("side") if d.get("side") in ("calls", "puts") else None
    chg = _f(d.get("mid_change_pct"))
    val = f"{side} {_pct(chg, 0)}" if side and chg is not None else ""
    if o.get("ok") is True:
        return _node("options", PASSED, val, f"Option prices backed the move ({val}).")
    if o.get("ok") is False:
        c = d.get("contradict") if isinstance(d.get("contradict"), dict) else {}
        cs = c.get("side") if c.get("side") in ("calls", "puts") else None
        cc = _f(c.get("mid_change_pct"))
        cv = f"{cs} {_pct(cc, 0)}" if cs and cc is not None else val
        return _node("options", STOPPED, cv, "The options bet the other way" +
                     (f" ({cv})." if cv else "."))
    if r.startswith("not read yet"):
        return _node("options", NOT_REACHED)
    if "market closed" in r:
        return _node("options", NEUTRAL, "closed", "Options are not read before 9:33 ET.")
    if "no option" in r:
        return _node("options", NEUTRAL, "no data", "No option prices to compare.")
    return _node("options", NEUTRAL, "quiet", "Options were quiet — neither for nor against.")


def _contract_label(c: Any) -> Optional[str]:
    from app.path_a.listen.public_api import contract_label
    return contract_label(c)


def _trade(row: dict, st: dict[str, dict], paper: Optional[dict],
           paper_on: bool = False, now: Optional[datetime] = None) -> dict:
    dec = st.get("decision")
    if dec is None:
        return _node("trade", None)
    d = _data(dec)
    if dec.get("ok") is True:
        if d.get("same_move_of") or row.get("outcome") == "repeat":
            return _node("trade", NEUTRAL, "same move",
                         "Same move as an earlier call today — not counted again.")
        if paper is None:
            # would_trade is saved first; the paper step follows within seconds. No paper
            # step after BOOKING_STALE_MIN (e.g. a restart mid-booking) → not booked.
            at = parse_iso(dec.get("at")) or parse_iso(row.get("heard_at"))
            stale = now is not None and at is not None and \
                (now - at) > timedelta(minutes=BOOKING_STALE_MIN)
            if paper_on and stale:
                return _node("trade", PASSED, "no paper", "No paper trade: not booked.")
            if paper_on:
                return _node("trade", CHECKING, "booking", "Booking the paper trade now.")
            return _node("trade", PASSED, "listen only", "Listening only — no trade placed.")
        if paper.get("booked"):
            lab = paper.get("contract") or "option"
            e = paper.get("entry")
            at = f" at ${e:.2f}" if isinstance(e, (int, float)) else ""
            return _node("trade", PASSED, lab, f"Paper trade booked: {lab}{at}.")
        return _node("trade", PASSED, "no paper",
                     f"No paper trade: {paper.get('reason') or 'not booked'}.")
    if d.get("session_ended"):
        return _node("trade", STOPPED, "closed",
                     "Heard too close to the close to finish checking." if d.get("cut_by_close")
                     else "Listening closed before the check finished.")
    r = _reason(dec)
    if "contradict" in r or "did not confirm" in r:
        return _node("trade", NOT_REACHED)            # stopped earlier, at stock / options
    return _node("trade", STOPPED, "too small",
                 "The stock moved, but not enough to trade without options backing.")


def build_path(row: dict, ticker: str, paper: Optional[dict] = None,
               gist_of: Optional[dict] = None, *, paper_on: bool = False,
               now: Optional[datetime] = None) -> list[dict]:
    """The seven nodes for one row (see the module docstring)."""
    st = _steps(row)
    heard = _heard(row)
    fresh, rel_f = _fresh_relevant(row, st, gist_of or {})
    rel, mat = _reads(row, st, ticker)
    if rel_f is not None:
        rel = rel_f
    nodes = [heard, fresh, rel, mat, _stock(row, st), _options(row, st),
             _trade(row, st, paper, paper_on, now)]
    # session ended at a stage before stock (e.g. heard at the close): the decision step
    # stops the trade node — show the stop at the first unreached node instead
    outcome = row.get("outcome") or "pending"
    closed = nodes[-1] if nodes[-1]["state"] == STOPPED and nodes[-1]["value"] == "closed" \
        else None
    # a volume item is checked move first: when it then stops at the reason, the stock
    # and options checks it already passed stay as they were
    vs = st.get("verdict")
    move_first = bool(vs and _data(vs).get("move_first"))
    stopped = False
    for n in nodes:
        if stopped:
            if move_first and n["key"] in ("stock", "options") and n["state"] is not None:
                continue
            n.update(state=NOT_REACHED, value="", why="")
            continue
        if n["state"] == STOPPED:
            stopped = True
            continue
        if n["state"] is None:
            if outcome == "pending":
                n.update(state=CHECKING, value="checking", why="Being checked now.")
                stopped = True                      # everything after: not reached yet
                continue
            if outcome == "would_trade":
                n.update(state=NOT_REACHED)
                continue
            # a final outcome with no stop recorded: the first unread node is where it ended
            why = {"error": "The check failed — no call.",
                   "unconfirmed": "Listening closed before the check finished.",
                   "dropped": "Not read further.",
                   "weak": "Did not pass the news read.",
                   "repeat": "Same story as earlier today — not counted again."}.get(
                outcome, "Not read further.")
            if closed is not None and n is not closed:
                n.update(state=STOPPED, value="closed", why=closed["why"])
            else:
                n.update(state=STOPPED, value="", why=why)
            stopped = True
    return [{**n, "label": LABEL[n["key"]]} for n in nodes]


def summary(path: Sequence[dict], row: dict) -> Optional[dict]:
    """The sentence under the path: where it stopped and why, or how it was confirmed.
    → {tone: stopped|confirmed|checking|neutral, at: label|None, text}."""
    stop = next((n for n in path if n["state"] == STOPPED), None)
    g = row.get("grading") if isinstance(row.get("grading"), dict) else {}
    if stop is not None:
        text = stop.get("why") or "No trade."
        if stop["key"] == "stock":
            fm = parse_iso(g.get("first_move_at"))
            heard = parse_iso(row.get("heard_at"))
            if fm is not None and heard is not None and (heard - fm).total_seconds() >= 30:
                text = (f"The move came at {hhmm(fm)}, before the news reached us at "
                        f"{hhmm(heard)}. " + text)
        if not text.rstrip(".").endswith("no trade"):
            text = text.rstrip(".") + ", so no trade."
        return {"tone": "stopped", "at": stop["label"], "text": text}
    chk = next((n for n in path if n["state"] == CHECKING), None)
    if chk is not None:
        return {"tone": "checking", "at": chk["label"], "text": chk.get("why") or "Being checked now."}
    trade = path[-1]
    if trade["state"] == PASSED:
        dec = _steps(row).get("decision")
        cs = _f(_data(dec).get("confirm_s"))
        tier = _data(dec).get("tier")
        tl = {"strong": "stock and options agree", "stock_only": "stock only, a big volume move",
              "flow_lead": "the options moved first"}.get(tier or "")
        head = f"Confirmed in {_secs(cs)}" if cs is not None else "Confirmed"
        return {"tone": "confirmed", "at": None,
                "text": head + (f" — {tl}" if tl else "") + ". " + (trade.get("why") or "")}
    if trade["state"] == NEUTRAL:
        return {"tone": "neutral", "at": trade["label"], "text": trade.get("why") or ""}
    return None


#: A confirmed move that booked a paper trade (§18.35 c) — the row's outcome word.
MOVE_WORD = "Paper trade"
MOVE_NOTE = "Paper only — not sent to your broker."


def move_path(path: Sequence[dict], paper: dict) -> list[dict]:
    """The decision path of a confirmed move that booked a paper trade: the checks it
    passed stay as they are; where the item's own path stopped (no news strong enough)
    it says so without calling it a stop of the trade, and the trade node shows the
    paper trade. Nothing reads "no trade" and nothing reads "not confirmed"."""
    lab = paper.get("contract") or "option"
    e = paper.get("entry")
    at = f" at ${e:.2f}" if isinstance(e, (int, float)) else ""
    out: list[dict] = []
    for n in path:
        n = dict(n)
        if n["key"] == "trade":
            n.update(state=PASSED, value=lab,
                     why=f"Paper trade booked: {lab}{at}. {MOVE_NOTE}")
        elif n["key"] == "stock" and n["state"] == PASSED:
            n.update(why="The stock made a sharp move on heavy volume.")   # no news to move "with"
        elif n["state"] in (STOPPED, CHECKING):
            n.update(state=NEUTRAL, value="no strong news",
                     why="No news strong enough to explain the move was found.")
        elif n["state"] is None:
            n.update(state=NOT_REACHED, value="", why="")
        out.append(n)
    return out


def move_summary(paper: dict) -> dict:
    lab = paper.get("contract") or "option"
    e = paper.get("entry")
    at = f" at ${e:.2f}" if isinstance(e, (int, float)) else ""
    return {"tone": "confirmed", "at": None,
            "text": "Confirmed move — the stock and the options both confirmed it; no news "
                    f"strong enough to explain it was found. Paper trade booked: {lab}{at}. "
                    + MOVE_NOTE}


def outcome_word(row: dict, paper: Optional[dict] = None) -> str:
    o = row.get("outcome") or "pending"
    if o == "would_trade":
        return "Traded" if paper and paper.get("booked") else "Confirmed"
    if o == "unconfirmed":
        dec = _steps(row).get("decision")
        return "Cut off by close" if _data(dec).get("cut_by_close") else "Not confirmed"
    if o == "dropped":
        return "Stale" if _reason(_steps(row).get("filter")).startswith("stale") else "Skipped"
    return {"repeat": "Repeat", "weak": "Weak", "error": "Error",
            "pending": "Checking"}.get(o, o.replace("_", " ").capitalize())


# --------------------------------------------------------------- the chart --

def _bar_ts(b: Any) -> Optional[datetime]:
    t = getattr(b, "ts", None)
    return t if isinstance(t, datetime) and t.tzinfo else None


def build_chart(row: dict, bars: Optional[Sequence[Any]],
                now: Optional[datetime] = None) -> Optional[dict]:
    """The price around the news: % vs the last close before it was heard, minute
    offsets from heard (bar END times — a close is the price at the bar's end).
    → {t0, source: "bars"|"follow_ups", points: [[min, pct]], move_min, confirm_min}
    or None with fewer than three points."""
    heard = parse_iso(row.get("heard_at"))
    if heard is None:
        return None
    g = row.get("grading") if isinstance(row.get("grading"), dict) else {}
    pts: list[list[float]] = []
    source = "bars"
    lo, hi = heard - timedelta(minutes=CHART_BEFORE_MIN), heard + timedelta(minutes=CHART_AFTER_MIN)
    usable = [(t, b) for b in (bars or ()) if (t := _bar_ts(b)) is not None]
    prior = [b for t, b in usable if t + timedelta(minutes=1) <= heard]
    ref = _f(getattr(prior[-1], "close", None)) if prior else None
    if ref and ref > 0:
        for t, b in usable:
            end = t + timedelta(minutes=1)
            c = _f(getattr(b, "close", None))
            if c is None or end < lo or end > hi or (now is not None and end > now):
                continue
            pts.append([round((end - heard).total_seconds() / 60.0, 2),
                        round((c / ref - 1.0) * 100.0, 3)])
    if len(pts) < CHART_MIN_POINTS:
        source, pts = "follow_ups", []
        px0, px = _f(g.get("px0")), g.get("px") if isinstance(g.get("px"), dict) else {}
        if px0 and px0 > 0 and px:
            pts.append([0.0, 0.0])
            for m, p in sorted(px.items(), key=lambda kv: _f(kv[0]) or 0):
                mm, pp = _f(m), _f(p)
                if mm is not None and pp:
                    pts.append([mm, round((pp / px0 - 1.0) * 100.0, 3)])
    if len(pts) < CHART_MIN_POINTS:
        return None
    pts.sort(key=lambda p: p[0])
    fm = parse_iso(g.get("first_move_at"))
    move_min = round((fm - heard).total_seconds() / 60.0, 2) if fm is not None else None
    if move_min is not None and not (-CHART_BEFORE_MIN <= move_min <= CHART_AFTER_MIN):
        move_min = None
    confirm_min = None
    if row.get("outcome") == "would_trade":
        cs = _f(_data(_steps(row).get("decision")).get("confirm_s"))
        confirm_min = round(cs / 60.0, 2) if cs is not None else None
    return {"t0": heard.isoformat(), "source": source, "points": pts,
            "move_min": move_min, "confirm_min": confirm_min}
