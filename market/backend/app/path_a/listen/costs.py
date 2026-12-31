"""What each listening source connects to, how often, and what it has cost.

Owner, 2026-12-29: "another tab under the listeners tab that would open up the
configurations of all the listening sources, their connection object, and next to it …
how much that source has spent for today so far, and … in all time since inception".

Pure: the service hands in what it read (health, settings, usage rows, model-call rows)
and this module shapes one row per source. Nothing here reads a secret — a credential
is reported as set or missing, never its value.

Money:
- X is pay per use. We count what X bills: every post delivered on the stream (or read
  as a parent post) and every account check. Prices are X's list prices; the bill
  itself is in the X developer console.
- A model call's cost is the figure stored with the call (``pa_llm_calls.cost_usd``),
  web searches included. A free model is stored as 0.
- Everything else has no per-use charge (public feeds, or part of a data plan).

"Since" is the first day we hold a record for, said on the row. Both are kept for
good: the X usage table is one row per day and never cleaned up; model-call rows are
removed after 90 days (``pa_roll_off``), so each finished day's total per provider is
written to ``pa_cost_days`` (migration 0065) before that — ``by_day`` / ``merge_days``
/ ``sum_days`` below. A day's total never goes down: of a stored day and the same day
counted again from the calls, the one with more calls is kept (the clean-up may have
cut through the oldest day).

Pace: how often a polled source is read can be changed on the page (``pace``); the
ranges are ``settings.PACE_RANGES`` and the page's values live in their own row.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

from app.path_a.listen.settings import PACE_RANGES

ET = ZoneInfo("America/New_York")

X_POST_USD = 0.005               # per post delivered (X pay-per-use list price)
X_LOOKUP_USD = 0.01              # per account check


@dataclass(frozen=True)
class Source:
    key: str
    name: str
    connects_to: str             # host / feed — never a URL with a key in it
    how: str                     # "stream" | "poll" | "on demand"
    billing: str
    paid: bool                   # True = charged per use
    # settings attributes that must ALL be set, per alternative: (("a","b"), ("c",))
    # = (a and b) or c. () = needs no credential.
    credentials: tuple[tuple[str, ...], ...] = ()
    listener: Optional[str] = None       # its key in the service's listener health


SOURCES: tuple[Source, ...] = (
    Source("x", "X posts", "api.x.com — filtered stream, one held connection", "stream",
           f"pay per use: ${X_POST_USD:.3f} per post delivered, ${X_LOOKUP_USD:.2f} per account check",
           True, (("x_bearer_token",), ("x_api_key", "x_api_secret")), "x"),
    Source("gemini", "Gemini (direct)", "generativelanguage.googleapis.com", "on demand",
           "pay per call; web searches are part of the call's cost", True,
           (("gemini_api_key",),)),
    Source("openrouter", "OpenRouter", "openrouter.ai", "on demand",
           "free models first; a paid model only when set as fallback", True,
           (("openrouter_api_key",),)),
    Source("benzinga", "Benzinga news", "stream.data.alpaca.markets — news stream", "stream",
           "no per-item charge (part of the Alpaca data plan)", False,
           (("alpaca_key_id", "alpaca_secret_key"),), "benzinga"),
    Source("wires", "Press wires", "prnewswire.com and businesswire.com feeds", "poll",
           "free public feeds", False, (), "wires"),
    Source("edgar", "SEC filings", "sec.gov — latest 8-K / 6-K feed", "poll",
           "free", False, (), "edgar"),
    Source("tape", "Volume watch", "Tradier — one-minute bars", "poll",
           "no per-call charge (Tradier plan)", False, (("active_tradier_token",),), "tape"),
    Source("options_flow", "Options flow", "Tradier — option chains", "poll",
           "no per-call charge (Tradier plan)", False, (("active_tradier_token",),),
           "options_flow"),
    Source("repos", "Repository watch", "api.github.com", "poll",
           "free (a token only raises the hourly limit)", False, ()),
    Source("btc", "Bitcoin price and volume", "ws-feed.exchange.coinbase.com (backup: ws.kraken.com)",
           "stream", "free, no account", False, ()),
    Source("btc_forums", "Bitcoin developer forums",
           "delvingbitcoin.org and the bitcoin-dev list (gnusha.org)", "poll",
           "free; the reads are part of Gemini's cost", False, ()),
)
MODEL_BACKENDS = ("gemini", "openrouter")


def credential(app_settings: Any, src: Source) -> Optional[bool]:
    """True = set, False = missing, None = needs none / cannot be told."""
    if not src.credentials or app_settings is None:
        return None
    def has(attr: str) -> bool:
        return bool(str(getattr(app_settings, attr, "") or "").strip())
    return any(all(has(a) for a in alt) for alt in src.credentials)


def pace(key: str, settings: Any, consts: Mapping[str, float], *, base: Any = None,
         defaults: Optional[Mapping[str, float]] = None) -> list[dict]:
    """How often a polled source is read: [{label, seconds, setting, min, max,
    default}]. ``setting`` is the name the page sends to change it (None = cannot be
    changed); ``default`` is what it goes back to when the page's own value is
    removed — the listeners' settings row (``base``) or, for the SEC and wire feeds,
    the pace they were built with (``defaults``)."""
    def one(label: str, setting: str, seconds: Any, default: Any) -> dict:
        rng = PACE_RANGES.get(setting)
        return {"label": label, "seconds": float(seconds),
                "setting": setting if rng else None,
                "min": rng[0] if rng else None, "max": rng[1] if rng else None,
                "default": float(default) if isinstance(default, (int, float)) else None}
    def s(label: str, attr: str) -> dict:
        return one(label, attr, getattr(settings, attr), getattr(base, attr, None))
    if key == "tape":
        return [s("tickers with a live story", "tape_poll_s"),
                s("the other tickers", "tape_slow_poll_s"),
                s("07:00–09:30 ET", "tape_quiet_poll_s")]
    if key == "options_flow":
        return [s("each round", "flow_poll_s")]
    if key == "repos":
        sec = getattr(getattr(settings, "repos", None), "check_s", None)
        return [one("each organisation", "repos.check_s", sec,
                    getattr(getattr(base, "repos", None), "check_s", None))] if sec else []
    if key in consts:
        return [one("each feed", f"{key}_poll_s", consts[key], (defaults or {}).get(key))]
    return []


def x_usd(posts: int, lookups: int) -> float:
    return round(max(0, int(posts)) * X_POST_USD + max(0, int(lookups)) * X_LOOKUP_USD, 4)


def et_day(ts: Any) -> Optional[date]:
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(ts, datetime) or ts.tzinfo is None:
        return None
    return ts.astimezone(ET).date()


def sum_calls(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict]:
    """Model-call rows → {backend: {usd, calls, searches, first_day}}. A row without a
    usable cost counts as a call of 0 (a free model, or a call that failed)."""
    out: dict[str, dict] = {}
    for r in rows:
        b = str(r.get("backend") or "").strip().lower() or "unknown"
        t = out.setdefault(b, {"usd": 0.0, "calls": 0, "searches": 0, "first_day": None})
        try:
            c = float(r.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            c = 0.0
        t["usd"] += c if c == c and 0 <= c < 1e6 else 0.0
        t["calls"] += 1
        try:
            t["searches"] += max(0, int(r.get("searches") or 0))
        except (TypeError, ValueError):
            pass
        d = et_day(r.get("ts"))
        if d is not None and (t["first_day"] is None or d < t["first_day"]):
            t["first_day"] = d
    return out


def _backend(r: Mapping[str, Any], field: str) -> str:
    return (str(r.get(field) or "").strip().lower() or "unknown")[:40]


def by_day(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[date, str], dict]:
    """Model-call rows → {(New York day, provider): {usd, calls, searches}}. A row whose
    time cannot be read belongs to no day and is left out."""
    out: dict[tuple[date, str], dict] = {}
    for r in rows:
        d = et_day(r.get("ts"))
        if d is None:
            continue
        one = sum_calls([r])
        for b, t in one.items():
            cur = out.setdefault((d, b), {"usd": 0.0, "calls": 0, "searches": 0})
            cur["usd"] += t["usd"]; cur["calls"] += t["calls"]; cur["searches"] += t["searches"]
    return out


def merge_days(stored: Iterable[Mapping[str, Any]], counted: Mapping[tuple[date, str], dict],
               *, before: date) -> tuple[dict[tuple[date, str], dict], list[dict]]:
    """The kept daily totals (``pa_cost_days`` rows) and the same days counted again
    from the calls still on file → (every finished day's total, the rows to write).
    Only days before ``before`` (today is still running). Per day and provider the
    version with MORE calls wins, a tie goes to the stored one — so a total never goes
    down once the clean-up has started to remove that day's calls."""
    days: dict[tuple[date, str], dict] = {}
    for r in stored:
        try:
            d = date.fromisoformat(str(r.get("day"))[:10])
            t = {"usd": float(r.get("usd") or 0.0), "calls": int(r.get("calls") or 0),
                 "searches": int(r.get("searches") or 0)}
        except (TypeError, ValueError):
            continue
        if d < before and t["usd"] == t["usd"] and t["usd"] >= 0:
            days[(d, _backend(r, "source"))] = t
    save: list[dict] = []
    for (d, b), t in sorted(counted.items()):
        if d >= before:
            continue
        cur = days.get((d, b))
        if cur is None or t["calls"] > cur["calls"]:
            days[(d, b)] = dict(t)
            save.append({"day": d.isoformat(), "source": b, "usd": round(t["usd"], 6),
                         "calls": int(t["calls"]), "searches": int(t["searches"])})
    return days, save


def last_day(stored: Iterable[Mapping[str, Any]], *, before: date) -> Optional[date]:
    """The newest kept day before ``before`` (None = nothing kept yet)."""
    out: Optional[date] = None
    for r in stored:
        try:
            d = date.fromisoformat(str(r.get("day"))[:10])
        except (TypeError, ValueError):
            continue
        if d < before and (out is None or d > out):
            out = d
    return out


def sum_days(days: Mapping[tuple[date, str], dict]) -> dict[str, dict]:
    """Daily totals → {provider: {usd, calls, searches, first_day}} (as ``sum_calls``)."""
    out: dict[str, dict] = {}
    for (d, b), t in days.items():
        cur = out.setdefault(b, {"usd": 0.0, "calls": 0, "searches": 0, "first_day": None})
        cur["usd"] += t["usd"]; cur["calls"] += t["calls"]; cur["searches"] += t["searches"]
        if t["calls"] and (cur["first_day"] is None or d < cur["first_day"]):
            cur["first_day"] = d
    return out


def _merge(a: Optional[Mapping[str, dict]], b: Optional[Mapping[str, dict]]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for part in (a or {}), (b or {}):
        for k, v in part.items():
            t = out.setdefault(k, {"usd": 0.0, "calls": 0, "searches": 0, "first_day": None})
            t["usd"] += v["usd"]; t["calls"] += v["calls"]; t["searches"] += v["searches"]
            fd = v.get("first_day")
            if fd is not None and (t["first_day"] is None or fd < t["first_day"]):
                t["first_day"] = fd
    return out


def build(*, day: date, settings: Any, app_settings: Any, health: Mapping[str, Any],
          repos_health: Optional[Mapping[str, Any]], consts: Mapping[str, float],
          x_days: Optional[list[Mapping[str, Any]]], x_live: Optional[Mapping[str, int]],
          calls_before: Optional[Mapping[str, dict]],
          calls_today: Optional[Mapping[str, dict]], base: Any = None,
          pace_defaults: Optional[Mapping[str, float]] = None,
          pace_set: Iterable[str] = (), kept: bool = True) -> dict:
    """One row per source. A figure that could not be read is None (shown as "not
    read"), never 0 — an unread bill must not look like a free day."""
    # ── X ──
    x_today = x_since = None
    x_units: Optional[dict] = None
    x_first: Optional[date] = None
    if x_days is not None:
        posts = lookups = 0
        t_posts = t_lookups = 0
        for r in x_days:
            try:
                d = date.fromisoformat(str(r.get("day"))[:10])
                p, l = int(r.get("posts") or 0), int(r.get("lookups") or 0)
            except (TypeError, ValueError):
                continue
            if d == day:
                t_posts, t_lookups = p, l
                continue                       # today is added below, from the larger count
            posts += p; lookups += l
            if p or l:
                x_first = d if x_first is None or d < x_first else x_first
        if x_live:                             # the stream's own count runs ahead of the saved row
            t_posts = max(t_posts, int(x_live.get("posts") or 0))
            t_lookups = max(t_lookups, int(x_live.get("lookups") or 0))
        x_units = {"posts": t_posts, "lookups": t_lookups}
        x_today = x_usd(t_posts, t_lookups)
        x_since = round(x_usd(posts, lookups) + x_today, 4)
        if (t_posts or t_lookups) and x_first is None:
            x_first = day
    # ── model calls ──
    calls_all = _merge(calls_before, calls_today) if calls_before is not None \
        and calls_today is not None else None
    rows: list[dict] = []
    known = {s.key for s in SOURCES}
    extra = sorted(set(calls_all or {}) - known)          # a backend we have no row for
    srcs = list(SOURCES) + [Source(b, b, "model provider", "on demand", "pay per call", True)
                            for b in extra]
    for src in srcs:
        h = dict(health.get(src.listener) or {}) if src.listener else {}
        if src.key == "repos" and repos_health is not None:
            h = {"state": repos_health.get("state"),
                 "detail": repos_health.get("stalled") or repos_health.get("detail") or ""}
        row: dict = {"key": src.key, "name": src.name, "connects_to": src.connects_to,
                     "how": src.how, "billing": src.billing, "paid": src.paid,
                     "credential": credential(app_settings, src),
                     "state": h.get("state"), "detail": h.get("detail") or "",
                     "connected_at": h.get("connected_at"), "last_item_at": h.get("last_item_at"),
                     "pace": pace(src.key, settings, consts, base=base, defaults=pace_defaults),
                     "today_usd": None, "since_usd": None, "since_day": None, "today": None}
        if src.key == "x":
            row.update(today_usd=x_today, since_usd=x_since,
                       since_day=x_first.isoformat() if x_first else None, today=x_units)
        elif src.key in MODEL_BACKENDS or src.key in extra:
            if calls_all is not None:
                t = (calls_today or {}).get(src.key) or {"usd": 0.0, "calls": 0, "searches": 0}
                a = calls_all.get(src.key) or {"usd": 0.0, "calls": 0, "first_day": None}
                row.update(today_usd=round(t["usd"], 4), since_usd=round(a["usd"], 4),
                           since_day=a["first_day"].isoformat() if a.get("first_day") else None,
                           today={"calls": t["calls"], "searches": t["searches"]})
        else:
            row.update(today_usd=0.0, since_usd=0.0)
        rows.append(row)
    paid = [r for r in rows if r["paid"]]
    def total(k: str) -> Optional[float]:
        vals = [r[k] for r in paid]
        return None if any(v is None for v in vals) else round(sum(vals), 4)
    firsts = [r["since_day"] for r in paid if r["since_day"]]
    return {"day": day.isoformat(), "sources": rows,
            "total": {"today_usd": total("today_usd"), "since_usd": total("since_usd"),
                      "since_day": min(firsts) if firsts else None},
            "x_prices": {"post_usd": X_POST_USD, "lookup_usd": X_LOOKUP_USD},
            # the pace settings the page has set itself (its own row)
            "pace_set": sorted(set(pace_set)),
            # True = finished days are kept for good (pa_cost_days); False = this
            # engine has no such table, so a model total covers the last 90 days only
            "kept_for_good": bool(kept), "call_history_days": 90}
