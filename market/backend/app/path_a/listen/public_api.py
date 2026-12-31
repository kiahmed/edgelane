"""The dashboard card's News tab: one ticker's listening result today (spec §18.15).

    GET /simmer/news/{symbol}/today

Any signed-in user with the Simmer tool (the same gate as every Simmer user route).
It returns only public market data: the ticker's day theme, the news items the
listeners judged material, and the listening-only watch result with how the stock
moved after. Never per-user rows, never prompts, steps or settings values.

Licensing (safe default, owner question pending): no verbatim third-party text. An
item carries OUR model's gist (≤ 20 words, our wording), the source name and the link
to the original — never the Benzinga headline or the X post text. The admin
Listeners page is unchanged.

Cheap on purpose: no LLM and no Tradier. Today's rows are the analyst's in-memory
snapshot merged with today's ``pa_listen_items`` rows (by id, memory wins), so a
midday restart or the in-memory cap never hides the morning's news. One 15 s cache
entry per symbol (the payload is the same for every user), filled single-flight.
"""
from __future__ import annotations

import asyncio
import html
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import get_current_user
from app.entitlements import ensure_tool
from app.path_a.listen.models import BTC

ET = ZoneInfo("America/New_York")
PATH = "/simmer/news/{symbol}/today"
#: NOT under /simmer/news/: routes/simmer.py has "/simmer/news/{symbol}", mounted first,
#: which would answer "/simmer/news/session" as a ticker (review 2026-12-28)
SESSION_PATH = "/simmer/market-session"
SESSION_LOOKAHEAD = 7            # days searched for the next trading day (hours.LOOKAHEAD_DAYS)
SYMBOL_RE = re.compile(r"^[A-Z][A-Z.\-]{0,9}$")
CACHE_S = 15.0
CACHE_MAX = 500
MAX_ITEMS = 10
MAX_EARLIER = 8
MARKET = frozenset({"tape", "options"})
MAX_THEME = 8
MAX_TEXT = 300
GRADE_MINUTES = ("10", "20")
DB_LIMIT = 2000                   # today's rows for one ticker (store pages 1,000 at a time)
DEFAULT_MIN_MATERIALITY = 0.6

#: Plain-words source labels (no internal names).
_PLATFORM_LABEL = {"benzinga": "Benzinga", "tape": "Volume spike", "options": "Options flow",
                   "ir": "Investor relations", "rss": "News feed", "web": "Web"}

Getter = Callable[[Request], Any]


def session_payload(svc: Any, now: datetime) -> dict:
    """Today's market session, for the dashboard's end-of-day note (owner, 2026-12-28:
    "these signals are only valid until market close today"). Straight from the market
    calendar the listeners read (``hours.MarketHours``, the one source for market
    hours): whether today is a trading day, its regular close (a half day's early
    close) and the next trading day. A day the calendar has not read is None — the
    page then shows no note instead of a guessed closing time."""
    day = now.astimezone(ET).date()
    out: dict = {"day": day.isoformat(), "trading": None, "close": None, "next_day": None}
    fn = getattr(getattr(getattr(svc, "parts", None), "hours", None), "session_of", None)
    if fn is None:
        return out
    try:
        today = fn(day)
        if today is None:
            return out
        trading, close = bool(today[0]), today[1]
        nxt = None
        for i in range(1, SESSION_LOOKAHEAD + 1):
            d = fn(day + timedelta(days=i))
            if d is None:
                break                             # not read: do not guess past it
            if d[0]:
                nxt = (day + timedelta(days=i)).isoformat()
                break
        return {"day": day.isoformat(), "trading": trading,
                "close": close.isoformat() if trading and close is not None else None,
                "next_day": nxt}
    except Exception:                                             # noqa: BLE001
        return out


async def require_news_access(user: dict = Depends(get_current_user)) -> dict:
    """The Simmer tool gate (same rule as routes.simmer.require_simmer_access)."""
    await ensure_tool(user, "simmer")
    return user


# ------------------------------------------------------------- formatting --

def plain(text: Any, cap: int = MAX_TEXT) -> Optional[str]:
    """Plain text: HTML entities decoded (twice, for ``&amp;amp;``), whitespace
    collapsed, capped. None for empty."""
    if text is None:
        return None
    s = str(text)
    for _ in range(2):
        u = html.unescape(s)
        if u == s:
            break
        s = u
    s = " ".join(s.split())
    return s[:cap] or None


def source_label(platform: Optional[str], author: Optional[str]) -> str:
    p = (platform or "").lower()
    a = plain(author, 40)
    if p == "x":
        return f"X · @{a.lstrip('@')}" if a else "X"
    if p == "stocktwits":
        return f"StockTwits · @{a.lstrip('@')}" if a else "StockTwits"
    if p == "edgar":
        return f"SEC {a}" if a else "SEC filing"
    if p == "wire":
        return a or "Press wire"
    return _PLATFORM_LABEL.get(p, a or p or "news")


def _safe_url(u: Any) -> Optional[str]:
    if not isinstance(u, str):
        return None
    u = u.strip()
    return u[:500] if re.match(r"^https?://[^\s<>\"'`]+$", u) else None


def _num(v: Any) -> Optional[float]:
    try:
        return None if v is None or isinstance(v, bool) else round(float(v), 4)
    except (TypeError, ValueError):
        return None


def _step(row: dict, name: str) -> Optional[dict]:
    for s in row.get("steps") or []:
        if isinstance(s, dict) and s.get("name") == name:
            return s
    return None


def is_material(row: dict) -> bool:
    """Material = its verdict passed (incl. a repeat of a material story), or a
    listening-only watch result."""
    if row.get("outcome") == "would_trade":
        return True
    v = _step(row, "verdict")
    return bool(v and v.get("ok") is True)


def public_item(row: dict) -> dict:
    """One flow row → the public fields (no steps, prompts, models, ids, and no
    third-party text: the gist is ours, the headline is never returned)."""
    v = row.get("verdict") if isinstance(row.get("verdict"), dict) else {}
    dec = _step(row, "decision") or {}
    stock = _step(row, "stock") or {}
    dd = dec.get("data") if isinstance(dec.get("data"), dict) else {}
    sd = stock.get("data") if isinstance(stock.get("data"), dict) else {}
    grading = row.get("grading") if isinstance(row.get("grading"), dict) else {}
    direction = row.get("direction") or v.get("direction")
    return {
        "heard_at": row.get("heard_at"),
        "source": source_label(row.get("platform"), row.get("author")),
        "gist": plain(v.get("gist"), 200),
        "direction": direction if direction in ("up", "down") else None,
        "materiality": _num(v.get("materiality")),
        "outcome": row.get("outcome"),
        "tier": dd.get("tier") if row.get("outcome") == "would_trade" else None,
        "confirm_s": _num(dd.get("confirm_s") if dd.get("confirm_s") is not None
                          else sd.get("confirm_s")),
        "lead_s": _num(grading.get("lead_s")),
        "url": _safe_url(row.get("url")),
    }


def _grading(row: dict) -> Optional[dict]:
    g = row.get("grading") if isinstance(row.get("grading"), dict) else {}
    fav = g.get("fav_pct") if isinstance(g.get("fav_pct"), dict) else {}
    adv = g.get("adv_pct") if isinstance(g.get("adv_pct"), dict) else {}
    out = {}
    for m in GRADE_MINUTES:
        out[f"fav_pct_{m}"] = _num(fav.get(m))
        out[f"adv_pct_{m}"] = _num(adv.get(m))
    return out if any(v is not None for v in out.values()) else None


def _theme_from_story(story: Any, material_ids: Optional[set] = None,
                     known_ids: Optional[set] = None,
                     min_materiality: float = DEFAULT_MIN_MATERIALITY) -> list[dict]:
    """Story lines whose item passed the verdict. A line whose item is not among
    today's rows is kept only at materiality ≥ the setting."""
    out = []
    for ln in story or []:
        if not isinstance(ln, dict):
            continue
        if material_ids is not None:
            iid = ln.get("item_id")
            if iid in material_ids:
                pass
            elif iid in (known_ids or set()):
                continue                                  # its item did not pass
            else:
                m = _num(ln.get("materiality"))
                if m is None or m < min_materiality:
                    continue
        g = plain(ln.get("gist"), 200)
        if not g:
            continue
        d = ln.get("direction")
        out.append({"at": ln.get("at"), "gist": g,
                    "direction": d if d in ("up", "down") else None})
    out.sort(key=lambda x: str(x.get("at") or ""))
    return out[-MAX_THEME:]


SIGNAL_KEYS = ("state", "sentiment", "materiality", "confirmed", "tier", "items_n")


def public_signal(rows: list[dict], now: Optional[datetime] = None,
                  listened: bool = True) -> dict:
    """The day signal readiness scores with (listen.readiness_feed, spec §18.17),
    reduced to what a user may see: state, net sentiment, confirmed, tier, count.
    ``listened`` False (before today's window, a closed day, the ticker not
    listened to) with nothing heard → "not_listening", the same as readiness."""
    from app.path_a.listen.readiness_feed import day_signal, not_listening
    sig = day_signal(rows, now or datetime.now(timezone.utc)) if (listened or rows) \
        else not_listening()
    return {k: sig.get(k) for k in SIGNAL_KEYS}


def _listened(state: str, now: Optional[datetime]) -> bool:
    if state == "listening":
        return True
    if state != "closed":                       # off / excluded / not_watched
        return False
    from app.path_a.listen.readiness_feed import listening_started
    return listening_started(now or datetime.now(timezone.utc))   # after today's close


#: Paper "no trade" reasons that touch users or internals → one public phrase.
_PRIVATE_REASON = ("user", "watchlist", "account", "failed", "refused")


def contract_label(c: Any) -> Optional[str]:
    """{strike, side, expiration} → "134P Dec 24" (None when incomplete)."""
    if not isinstance(c, dict):
        return None
    try:
        k = float(c.get("strike"))
        d = date.fromisoformat(str(c.get("expiration") or "")[:10])
    except (TypeError, ValueError):
        return None
    side = str(c.get("side") or "").lower()
    cp = "C" if side == "call" else "P" if side == "put" else None
    if cp is None:
        return None
    return f"{k:g}{cp} {d:%b} {d.day}"


def public_paper(row: dict) -> Optional[dict]:
    """The item's paper step → {booked, contract, entry, reason}: whether a paper
    trade was booked, its contract and entry. Never user counts or user data."""
    st = _step(row, "paper")
    if not st:
        return None
    data = st.get("data") if isinstance(st.get("data"), dict) else {}
    try:
        booked = int(data.get("booked") or 0) > 0
    except (TypeError, ValueError):
        booked = bool(data.get("booked"))
    entry = data.get("entry")
    entry = round(float(entry), 2) if isinstance(entry, (int, float)) and \
        not isinstance(entry, bool) else None
    out = {"booked": booked, "contract": contract_label(data.get("contract")),
           "entry": entry if booked else None, "reason": None}
    if not booked:
        out["reason"] = paper_reason_words(data.get("reason"))
    return out


def move_paper(row: dict) -> Optional[dict]:
    """A confirmed-move paper trade booked beside this item (§18.35 c) → the same
    shape as ``public_paper``, or None. Only a BOOKED one counts: a row follows its own
    booked step, never the rule's state now — so a day with no booked signal reads
    exactly as it did before this existed, and a move listed while the rule was live
    stays listed for that day."""
    st = _step(row, "move_signal")
    if not st or st.get("ok") is not True:
        return None
    data = st.get("data") if isinstance(st.get("data"), dict) else {}
    try:
        if int(data.get("booked") or 0) <= 0:
            return None
    except (TypeError, ValueError):
        return None
    entry = data.get("entry")
    entry = round(float(entry), 2) if isinstance(entry, (int, float)) and \
        not isinstance(entry, bool) else None
    return {"booked": True, "contract": contract_label(data.get("contract")),
            "entry": entry, "reason": None, "kind": "move"}


#: Our words for a confirmed move — true for both halves of the rule (no news found,
#: or only minor news). No threshold, no test number, nothing of the bar.
MOVE_GIST = ("Confirmed move — the stock and the options both confirmed a sharp move; "
             "no news strong enough to explain it was found.")


def paper_reason_words(reason: Any) -> str:
    """The trader's refusal → our own short words, never a threshold or setting value
    (review batch 11 LOW 3)."""
    r = str(reason or "").lower()
    for keys, words in (
            (("spread",), "the option spread was too wide"),
            (("late in the day",), "only the strongest calls trade this late in the day"),
            (("after", "count from", "market closed"), "outside paper-trading hours"),
            (("read failed",), "not booked"),           # ours, not a limit (before "limit")
            (("limit",), "the trade limit was reached"),
            (("calendar",), "market hours were not confirmed"),
            (("paper trades are off",), "paper trading is off"),
            (("0dte", "no option", "quoted", "expiration", "mid"), "no suitable option was quoted"),
            (("excluded", "not listened"), "this ticker is not listened to"),
            (("nobody",), "nobody is watching this ticker")):
        if any(k in r for k in keys):
            return words
    return "not booked"


def own_gist(row: dict) -> Optional[str]:
    """Our words for a row: the model's gist, or — for the tape / options ears, whose
    "headline" we write ourselves — that line without the ticker. None otherwise
    (a publisher's headline or a post's text is never shown)."""
    v = row.get("verdict") if isinstance(row.get("verdict"), dict) else {}
    g = plain(v.get("gist"), 200)
    if g:
        return g
    if row.get("platform") in MARKET:
        h = plain(row.get("headline"), 200) or ""
        t = str(row.get("ticker") or "")
        if t and h.upper().startswith(t + " "):
            h = h[len(t) + 1:]
        label = "Volume spike" if row.get("platform") == "tape" else "Options flow"
        return f"{label} {h}".strip() if h else label
    return None


def _notable(row: dict, gist_of: dict) -> bool:
    """An earlier-today row worth a line: it has our own words to show."""
    if is_material(row) or own_gist(row):
        return True
    rep = next((s for s in row.get("steps") or [] if isinstance(s, dict)
                and s.get("name") == "filter"), None)
    rid = ((rep or {}).get("data") or {}).get("repeat_of") if isinstance(rep, dict) else None
    return bool(rid and gist_of.get(rid))


OPEN_ET = (9, 30)                   # the regular open, New York time


def plain_spike(row: dict) -> bool:
    """A volume spike with nothing more to say: no reason was found for it and nothing
    was traded on it. It happened — that is all the row would tell — so the News tab
    counts these in one line instead of listing each (owner, 2026-12-28)."""
    if row.get("platform") != "tape" or is_material(row):
        return False
    v = row.get("verdict") if isinstance(row.get("verdict"), dict) else {}
    if move_paper(row) is not None:              # a paper trade was booked on it: listed
        return False
    return not plain(v.get("gist"), 200) and public_paper(row) is None


def spike_counts(rows: list[dict]) -> Optional[dict]:
    """How many plain volume spikes today, before the open and since: every one that
    is not listed is counted, whatever became of it — it happened. None when there
    were none."""
    before = since = 0
    for r in rows:
        if not plain_spike(r):
            continue
        try:
            at = datetime.fromisoformat(str(r.get("heard_at") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        local = at.astimezone(ET)
        if (local.hour, local.minute) < OPEN_ET:
            before += 1
        else:
            since += 1
    return {"before_open": before, "since_open": since} if before or since else None


def rich_item(row: dict, symbol: str, gist_of: dict, bars: Any = None,
              now: Optional[datetime] = None, paper_on: bool = False) -> dict:
    """public_item + its decision path, the sentence under it, the outcome word and
    the price chart (all our own words and numbers)."""
    from app.path_a.listen import public_path as pp
    it = public_item(row)
    mp = move_paper(row)
    if mp is not None:
        # a confirmed move that booked a paper trade: its own words, trade and outcome
        # — never "not confirmed", never "no trade" (the item's own outcome and steps
        # are untouched; this is how the row is told)
        path = pp.build_path(row, symbol, None, gist_of, paper_on=paper_on,
                             now=now or datetime.now(timezone.utc))
        path = pp.move_path(path, mp)
        it.update({"gist": MOVE_GIST, "outcome": "confirmed_move", "paper": mp, "path": path, "summary": pp.move_summary(mp),
                   "outcome_word": pp.MOVE_WORD,
                   "chart": pp.build_chart(row, bars, now)})
        return it
    if not it["gist"]:
        it["gist"] = own_gist(row)
        if not it["gist"]:
            rep = (_step(row, "filter") or {}).get("data") or {}
            ref = gist_of.get(rep.get("repeat_of")) if isinstance(rep, dict) else None
            it["gist"] = f"Same story: {ref}" if ref else None
    paper = public_paper(row)
    path = pp.build_path(row, symbol, paper, gist_of, paper_on=paper_on,
                         now=now or datetime.now(timezone.utc))
    it.update({"paper": paper, "path": path, "summary": pp.summary(path, row),
               "outcome_word": pp.outcome_word(row, paper),
               "chart": pp.build_chart(row, bars, now)})
    return it


def build_payload(symbol: str, day: date, state: str, opens_at: Optional[str],
                  rows: list[dict], story: Any,
                  min_materiality: float = DEFAULT_MIN_MATERIALITY,
                  now: Optional[datetime] = None, *, bars: Any = None,
                  sources: Optional[list[str]] = None, paper_on: bool = False) -> dict:
    """The response body from today's flow rows and story lines. ``bars``: the tape's
    cached 1-min bars for the chart (never fetched here); ``sources``: the listening
    sources' plain labels for the pill row."""
    rows = [r for r in rows if isinstance(r, dict) and str(r.get("day") or day.isoformat())
            == day.isoformat()]
    rows.sort(key=lambda r: str(r.get("heard_at") or ""), reverse=True)
    gist_of = {r.get("id"): g for r in rows if (g := own_gist(r))}
    material = [r for r in rows if is_material(r)]
    items = [public_item(r) for r in material[:MAX_ITEMS]]
    latest = rich_item(material[0], symbol, gist_of, bars, now, paper_on) if material else None
    # (a booked confirmed move is listed here, with the earlier rows — it is not news,
    # so it is never ``latest``, never in ``items`` and never makes ``has_news`` true)
    earlier = [rich_item(r, symbol, gist_of, bars, now, paper_on) for r in
               [r for r in rows if r is not (material[0] if material else None)
                and (_notable(r, gist_of) or move_paper(r) is not None)
                and not plain_spike(r)][:MAX_EARLIER]]
    fires = [r for r in material if r.get("outcome") == "would_trade"]
    watch = None
    grading = None
    if fires:
        top = fires[0]
        dec = _step(top, "decision") or {}
        p = public_item(top)
        watch = {"count": len(fires), "direction": p["direction"], "tier": p["tier"],
                 "confirm_s": p["confirm_s"], "gist": p["gist"], "source": p["source"],
                 "at": dec.get("at") or top.get("heard_at"), "listening_only": True,
                 "paper": public_paper(top)}
        grading = _grading(top)
    theme = _theme_from_story(story, {r.get("id") for r in material},
                              {r.get("id") for r in rows}, min_materiality)
    if not theme:                     # no live story: the material items' own gists
        theme = _theme_from_story([{"at": i["heard_at"], "gist": i["gist"],
                                    "direction": i["direction"]} for i in items if i["gist"]])
    booked = sum(1 for r in rows if (public_paper(r) or {}).get("booked")
                 or move_paper(r) is not None)
    return {"symbol": symbol, "day": day.isoformat(), "state": state,
            "opens_at": opens_at if state == "closed" else None,
            "has_news": bool(material), "theme": theme,
            "latest": latest, "items": items, "earlier": earlier,
            "volume_spikes": spike_counts(rows),
            "watch_result": watch, "grading": grading,
            "pills": {"sources": list(sources or []), "heard_n": len(rows),
                      "material_n": len(material), "paper_booked_n": booked},
            "signal": public_signal(rows, now, listened=_listened(state, now))}


def source_labels(svc: Any, sym: str) -> list[str]:
    """What listens for this ticker, in plain words with counts (no handles)."""
    if svc is None:
        return []
    def on(key: str) -> bool:
        try:
            return bool(svc.listener_enabled(key))
        except Exception:                                         # noqa: BLE001
            return False
    rows = [s for s in (getattr(svc, "sources", None) or [])
            if getattr(s, "enabled", True) and getattr(s, "ticker", None) in (sym, "*")]
    def n(platform: str, ticker: str = sym) -> int:
        return sum(1 for s in rows if s.platform == platform and s.ticker == ticker)
    out = []
    if on("benzinga"):
        out.append("Benzinga")
    if on("x") and n("x"):
        out.append(f"X {n('x')}")
    if on("x") and n("x", "*"):
        out.append("Market desk")
    if on("wires") and n("wire"):
        out.append(f"Wires {n('wire')}")
    if on("edgar") and n("edgar"):
        out.append("SEC")
    if on("tape"):
        out.append("Volume")
    if on("options_flow"):
        out.append("Options flow")
    return out


def tape_bars(svc: Any, sym: str) -> Any:
    """The tape's cached 1-min bars for ``sym`` (no fetch): the analyst's tape, else
    the tape listener. None when neither has any."""
    if svc is None:
        return None
    srcs = []
    a = (getattr(svc, "analysts", None) or {}).get(sym)
    if a is not None:
        srcs.append(getattr(getattr(a, "d", None), "tape", None))
    parts = getattr(svc, "parts", None)
    srcs.append((getattr(parts, "listeners", None) or {}).get("tape"))
    for t in srcs:
        try:
            b = t.bars(sym) if t is not None else None
        except Exception:                                         # noqa: BLE001
            b = None
        if b:
            return b
    return None


def merge_rows(memory: Optional[list], db: Optional[list]) -> Optional[list[dict]]:
    """Today's rows: the DB's, overridden by memory's (by id). None only when the
    DB read failed and memory has nothing."""
    if db is None and not memory:
        return None
    out: dict[str, dict] = {}
    for r in db or []:
        if isinstance(r, dict):
            out[str(r.get("id"))] = r
    for r in memory or []:
        if isinstance(r, dict):
            out[str(r.get("id"))] = r
    return list(out.values())


# ------------------------------------------------------------------ router --

def _service(request: Request) -> Any:
    return getattr(request.app.state, "path_a_listen", None)


_fallback_store: Any = None


def _default_store(request: Request) -> Any:
    """The service's store, or a read-only ListenStore on the admin client."""
    svc = _service(request)
    st = getattr(svc, "store", None) if svc is not None else None
    if st is not None:
        return st
    global _fallback_store
    if _fallback_store is None:
        try:
            from app import supabase_admin
            from app.path_a.listen.store import ListenStore
            _fallback_store = ListenStore(supabase_admin)
        except Exception:                                         # noqa: BLE001
            return None
    return _fallback_store


def _now() -> datetime:
    return datetime.now(timezone.utc)


def build_router(*, get_service: Getter = _service, get_store: Getter = _default_store,
                 clock: Callable[[], datetime] = _now,
                 monotonic: Callable[[], float] = time.monotonic) -> APIRouter:
    router = APIRouter()
    cache: dict[str, tuple[float, dict]] = {}
    inflight: dict[str, asyncio.Future] = {}

    def state_of(svc: Any, sym: str) -> tuple[str, Optional[str]]:
        if svc is None:
            return "off", None
        try:
            if sym in getattr(svc, "excluded", frozenset()):
                return "excluded", None
            if not bool(svc.settings.enabled):
                return "off", None
            watched = sym in (getattr(svc, "tickers", None) or {}) or \
                sym in (getattr(svc, "on_demand", None) or {})
            if not watched:
                return "not_watched", None
            if not bool(getattr(svc, "window_open", False)):
                nxt = svc.next_start() if hasattr(svc, "next_start") else None
                return "closed", nxt.isoformat() if nxt else None
            return "listening", None
        except Exception:                                         # noqa: BLE001
            return "off", None

    async def rows_and_story(request: Request, svc: Any, sym: str,
                             day: date) -> tuple[Optional[list[dict]], Any]:
        snap = None
        if svc is not None:
            try:
                snap = svc._analyst_snapshot(sym)
            except Exception:                                     # noqa: BLE001
                snap = None
        today = bool(snap) and str(snap.get("day") or "") == day.isoformat()
        memory = list(snap.get("items") or []) if today else []
        db = None
        store = get_store(request)
        if store is not None:
            try:
                db = await store.items(ticker=sym, day=day, limit=DB_LIMIT)
            except Exception:                                     # noqa: BLE001
                db = None
        story = snap.get("story") if today else None
        if today and hasattr(svc, "day_story"):
            # the lines saved before a restart earlier today belong to the day too
            try:
                await svc.load_saved_story()
                story = svc.day_story(sym, snap)
            except Exception:                                     # noqa: BLE001
                pass
        return merge_rows(memory, db), story

    def paper_on(svc: Any) -> bool:
        try:
            return bool(svc.settings.enabled) and bool(svc.settings.paper)
        except Exception:                                         # noqa: BLE001
            return False

    def min_mat(svc: Any) -> float:
        try:
            return float(svc.settings.min_materiality)
        except Exception:                                         # noqa: BLE001
            return DEFAULT_MIN_MATERIALITY

    async def fill(request: Request, sym: str) -> dict:
        svc = get_service(request)
        day = clock().astimezone(ET).date()
        state, opens_at = state_of(svc, sym)
        rows, story = await rows_and_story(request, svc, sym, day)
        if rows is None:
            raise HTTPException(503, "news is unavailable right now")
        return build_payload(sym, day, state, opens_at, rows, story, min_mat(svc),
                             clock(), bars=tape_bars(svc, sym),
                             sources=source_labels(svc, sym), paper_on=paper_on(svc))

    @router.get(SESSION_PATH, dependencies=[Depends(require_news_access)])
    async def session_today(request: Request):
        return session_payload(get_service(request), clock())

    @router.get(PATH, dependencies=[Depends(require_news_access)])
    async def news_today(request: Request, symbol: str):
        sym = (symbol or "").strip().upper()
        if not SYMBOL_RE.match(sym) or sym == BTC:        # Bitcoin is the admin page's alone
            raise HTTPException(422, "bad symbol")
        hit = cache.get(sym)
        t = monotonic()
        if hit is not None and t - hit[0] < CACHE_S:
            return hit[1]
        fut = inflight.get(sym)
        if fut is not None:                       # single-flight: share the fill in progress
            return await asyncio.shield(fut)
        fut = asyncio.get_running_loop().create_future()
        inflight[sym] = fut
        try:
            body = await fill(request, sym)
        except asyncio.CancelledError:
            fut.cancel()
            raise
        except Exception as e:                                    # noqa: BLE001
            fut.set_exception(e)
            fut.exception()                       # retrieved: no "never retrieved" warning
            raise
        finally:
            inflight.pop(sym, None)
        fut.set_result(body)
        if len(cache) >= CACHE_MAX:
            cache.clear()
        cache[sym] = (monotonic(), body)
        return body

    return router


#: Mounted with the listen admin router (api.router includes it).
router = build_router()
