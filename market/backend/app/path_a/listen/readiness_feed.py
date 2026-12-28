"""The listeners' per-ticker day signal, shaped for the credit-readiness board
(spec §18.17; owner, 2026-12-22).

Readiness used to ingest Alpaca/Finnhub/RSS headlines, score each one with Gemini
and aggregate a 31-day trailing sentiment + a news-velocity burst test
(``simmer_news.refresh_news``). That is retired. Readiness now reads what the
listeners already decided for the ticker TODAY — the material, directional items
and whether the stock confirmed them — and this module maps it onto the exact
research fields the readiness engine already consumes, so the composite gate keeps
working unchanged:

=====================  ====================================================
research field          from the listener's day (today, ET)
=====================  ====================================================
``sentiment_score``     signed, weighted mean of today's MATERIAL items:
                        Σ w·m·sign / Σ w, clamped −1..+1. ``m`` = the item's
                        verdict materiality (0.6 when missing), sign +1 up /
                        −1 down. ``w``: a confirmed watch result (would_trade)
                        2.0, still confirming 1.0, stock did not follow
                        (unconfirmed) 0.5. 0.0 when nothing material was heard
                        (a real "quiet day", not missing data).
``sentiment_n``         number of material items today (0 = quiet day).
``sentiment_horizon_days``  1 when anything material today (today's catalyst
                        lands now), else 999 (undated → the engine's horizon
                        gate keeps sentiment inert).
``velocity_p``          0.0 for the WHOLE BURST_MIN minutes after a confirmed
                        move → the engine's burst suppression all that time;
                        ``WARN_P`` (0.01) when material news is live but
                        unconfirmed or the confirmed move is older → the
                        engine's "elevated" ×0.85; 1.0 otherwise.
``velocity_tier``       "alert" keeps its old meaning: the ``velocity_burst``
                        invalidator voids every tier-1 TTL on the next read.
                        ONE-SHOT: "alert" fires once per confirmed move — the
                        first readiness read after it — keyed by the item id
                        (``velocity_alert_id``, persisted in the research
                        cache so a restart never re-fires it). After that the
                        same move reads "warn" (velocity_p still 0.0) until
                        BURST_MIN has passed; then "warn" / 0.01.
=====================  ====================================================

Before the listening window opens (07:00 ET by default), on a closed day, or
with the listeners switched off, the feed reads ``not_listening``: every field
None ("no news data", so the engine's data quality does not count news) — a
quiet day only means 0.0 once the listeners have actually been listening.

Not served any more (neutral): the 31-day trailing sentiment trend and the
negative-binomial news-count baseline. The listener is per-day by design.

A failed read returns ``None`` fields (the engine treats that as "no news data",
which lowers its data-quality score) — never an invented 0.0.
Read only: no LLM, no Tradier, no writes."""
from __future__ import annotations

import logging
import time as _time
from datetime import date, datetime, timezone
from typing import Any, Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("edgelane.path_a.listen.readiness_feed")
ET = ZoneInfo("America/New_York")

UNDATED = 999
DEFAULT_MATERIALITY = 0.6
W_CONFIRMED = 2.0
W_PENDING = 1.0
W_UNCONFIRMED = 0.5
BURST_MIN = 60.0          # a confirmed move counts as a "burst" for this long
WARN_P = 0.01             # == simmer_config.VELOCITY["warn_p"] (elevated, ×0.85)
ALERT_P = 0.0             # ≤ VELOCITY["alert_p"] (burst suppression)
QUIET_P = 1.0
CACHE_S = 60.0
DB_LIMIT = 2000

ItemsReader = Callable[[str, date], Awaitable[Optional[list[dict]]]]


def _num(v: Any) -> Optional[float]:
    try:
        return None if v is None or isinstance(v, bool) else float(v)
    except (TypeError, ValueError):
        return None


def _step(row: dict, name: str) -> Optional[dict]:
    for s in row.get("steps") or []:
        if isinstance(s, dict) and s.get("name") == name:
            return s
    return None


def _ts(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, str) and v.strip():
        s = v.strip().replace("Z", "+00:00")
        try:
            d = datetime.fromisoformat(s)
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return None


def is_material(row: dict) -> bool:
    """Same rule as the News tab: the verdict passed, or a watch result."""
    if row.get("outcome") == "would_trade":
        return True
    v = _step(row, "verdict")
    return bool(v and v.get("ok") is True)


def _direction(row: dict) -> int:
    v = row.get("verdict") if isinstance(row.get("verdict"), dict) else {}
    d = row.get("direction") or v.get("direction")
    return 1 if d == "up" else -1 if d == "down" else 0


def _weight(row: dict) -> float:
    o = row.get("outcome")
    if o == "would_trade":
        return W_CONFIRMED
    if o == "unconfirmed":
        return W_UNCONFIRMED
    return W_PENDING


def _confirmed_at(row: dict) -> Optional[datetime]:
    dec = _step(row, "decision") or {}
    return _ts(dec.get("at")) or _ts(row.get("heard_at"))


def _blank(state: str) -> dict:
    return {"state": state, "sentiment": None, "materiality": None,
            "confirmed": False, "tier": None, "last_at": None, "gist": None,
            "items_n": None, "velocity_p": None, "velocity_tier": None,
            "alert_id": None, "horizon_days": UNDATED}


def not_listening() -> dict:
    """The listeners have not listened yet today (or are off): no news data."""
    return _blank("not_listening")


def _item_key(row: dict) -> Optional[str]:
    k = row.get("id")
    if k is None or str(k).strip() == "":
        h = row.get("heard_at")
        return f"{row.get('ticker') or ''}@{h}" if h else None
    return str(k)


def day_signal(rows: Optional[list[dict]], now: datetime) -> dict:
    """Today's listener rows for ONE ticker → the day signal (pure).

    ``rows`` None = the read failed. Returns:
    {state: none|material_up|material_down|mixed|unconfirmed|unknown,
     sentiment −1..+1 | None,
     materiality 0..1 | None, confirmed: bool, tier, last_at, gist, items_n,
     velocity_p, velocity_tier, alert_id, horizon_days}

    ``alert_id`` names the confirmed item behind a fresh burst ("alert"); the
    one-shot rule in ``research_updates`` downgrades it once it has fired."""
    if rows is None:
        return _blank("unknown")
    mat = [r for r in rows if isinstance(r, dict) and is_material(r)]
    mat.sort(key=lambda r: str(r.get("heard_at") or ""))
    if not mat:
        return {"state": "none", "sentiment": 0.0, "materiality": 0.0,
                "confirmed": False, "tier": None, "last_at": None, "gist": None,
                "items_n": 0, "velocity_p": QUIET_P, "velocity_tier": "none",
                "alert_id": None, "horizon_days": UNDATED}
    num = den = 0.0
    mmax = 0.0
    signs = set()
    for r in mat:
        v = r.get("verdict") if isinstance(r.get("verdict"), dict) else {}
        m = _num(v.get("materiality"))
        m = DEFAULT_MATERIALITY if m is None else max(0.0, min(1.0, m))
        sgn = _direction(r)
        w = _weight(r)
        num += w * m * sgn
        den += w
        mmax = max(mmax, m)
        if sgn:
            signs.add(sgn)
    score = max(-1.0, min(1.0, num / den)) if den else 0.0
    fires = [r for r in mat if r.get("outcome") == "would_trade"]
    confirmed = bool(fires)
    tier = None
    p, vtier, alert_id = WARN_P, "warn", None
    if fires:
        top = fires[-1]
        dd = ((_step(top, "decision") or {}).get("data") or {})
        tier = dd.get("tier") if isinstance(dd, dict) else None
        at = _confirmed_at(top)
        if at is not None and (now - at).total_seconds() / 60.0 <= BURST_MIN:
            p, vtier, alert_id = ALERT_P, "alert", _item_key(top)
    if not confirmed and all(r.get("outcome") == "unconfirmed" for r in mat):
        state = "unconfirmed"          # material news, but the stock did not follow
    else:
        state = ("material_up" if signs == {1} else "material_down" if signs == {-1}
                 else "mixed")
    last = mat[-1]
    lv = last.get("verdict") if isinstance(last.get("verdict"), dict) else {}
    return {"state": state, "sentiment": round(score, 4), "materiality": round(mmax, 4),
            "confirmed": confirmed, "tier": tier, "last_at": last.get("heard_at"),
            "gist": (str(lv.get("gist"))[:200] if lv.get("gist") else None),
            "items_n": len(mat), "velocity_p": p, "velocity_tier": vtier,
            "alert_id": alert_id, "horizon_days": 1}


def research_updates(sig: dict, fired_id: Optional[str] = None) -> dict:
    """Day signal → the simmer_research_cache fields readiness already reads.

    ``fired_id`` is the persisted ``velocity_alert_id`` (the last move whose
    "alert" already fired). One-shot: a fresh burst for THAT item reads tier
    "warn" — ``velocity_p`` stays 0.0, so the suppression lasts the whole burst;
    only the tier (the TTL invalidator) is one-shot. A new confirmed item fires
    "alert" once and becomes the new id. The id is carried across quiet reads, so
    the same move can never fire twice."""
    p, vtier = sig.get("velocity_p"), sig.get("velocity_tier")
    # one spelling for both: the id saved before 2026-12-28 has the database's dashes
    from app.path_a.listen.store import own_id
    aid = own_id(sig.get("alert_id"))
    keep = None if fired_id is None or str(fired_id) == "" else str(own_id(str(fired_id)))
    if vtier == "alert" and aid:
        if keep == str(aid):
            vtier = "warn"                     # already fired: p stays ALERT_P
        else:
            keep = str(aid)                    # fires now, and only now
    out = {"sentiment_score": sig.get("sentiment"),
           "sentiment_n": sig.get("items_n"),
           "sentiment_horizon_days": sig.get("horizon_days", UNDATED),
           "velocity_p": p,
           "velocity_tier": vtier,
           "_listener_signal": sig}
    if keep is not None:
        out["velocity_alert_id"] = keep
    return out


# ---------------------------------------------------------- listening window --

_svc: Any = None


def attach(svc: Any) -> None:
    """The listen service (wiring, same process): its live window and switch."""
    global _svc
    _svc = svc


def listening_started(now: datetime, svc: Any = None, symbol: Optional[str] = None) -> bool:
    """Have the listeners been listening today (to ``symbol``, when given)? A
    trading day at or after the window start (settings ``listen_start``, 07:00 ET
    by default), the listeners switched on, and the ticker neither excluded nor
    unwatched. No service attached → the default window on the weekday calendar.
    Never raises (a broken probe reads "not listening")."""
    from app.path_a.listen.hours import LISTEN_END, LISTEN_START, MarketHours
    svc = _svc if svc is None else svc
    start, end, hours = LISTEN_START, LISTEN_END, None
    try:
        if svc is not None:
            s = svc.settings
            if not bool(getattr(s, "enabled", True)):
                return False
            if symbol:
                sym = str(symbol).upper()
                if sym in (getattr(svc, "excluded", None) or ()):
                    return False
                if sym not in (getattr(svc, "tickers", None) or {}) and \
                        sym not in (getattr(svc, "on_demand", None) or {}):
                    return False
            start = getattr(s, "listen_start", None) or start
            end = getattr(s, "listen_end", None) or end
            hours = getattr(getattr(svc, "parts", None), "hours", None)
        win = (hours or MarketHours(None)).listen_window(now, start, end)
    except Exception as e:                                        # noqa: BLE001
        log.warning("readiness_feed: window probe failed (%s)", type(e).__name__)
        return False
    return win is not None and now >= win[0]


# ------------------------------------------------------------------ reader --

_store: Any = None
_cache: dict[str, tuple[float, dict]] = {}


def _default_reader() -> Optional[ItemsReader]:
    global _store
    if _store is None:
        try:
            from app import supabase_admin
            from app.path_a.listen.store import ListenStore
            _store = ListenStore(supabase_admin)
        except Exception as e:                                    # noqa: BLE001
            log.warning("readiness_feed: no store (%s)", type(e).__name__)
            return None
    st = _store

    async def read(sym: str, day: date) -> Optional[list[dict]]:
        return await st.items(ticker=sym, day=day, limit=DB_LIMIT)
    return read


async def signal_for(symbol: str, *, reader: Optional[ItemsReader] = None,
                     now: Optional[datetime] = None,
                     monotonic: Callable[[], float] = _time.monotonic,
                     listening: Optional[Callable[[datetime], bool]] = None) -> dict:
    """Today's day signal for ``symbol`` (cached CACHE_S per symbol). Never raises.
    Before the listeners have listened today → ``not_listening`` (no read)."""
    sym = str(symbol or "").upper()
    now = now or datetime.now(timezone.utc)
    try:
        started = listening(now) if listening is not None else \
            listening_started(now, symbol=sym)
    except Exception:                                             # noqa: BLE001
        started = False
    if not started:
        return not_listening()                 # no read, never cached
    hit = _cache.get(sym) if reader is None else None
    if hit is not None and monotonic() - hit[0] < CACHE_S:
        return hit[1]
    rd = reader or _default_reader()
    rows: Optional[list[dict]] = None
    if rd is not None:
        try:
            rows = await rd(sym, now.astimezone(ET).date())
        except Exception as e:                                    # noqa: BLE001
            log.warning("readiness_feed: read failed for %s: %s", sym, type(e).__name__)
            rows = None
    if isinstance(rows, list):
        rows = [r for r in rows if isinstance(r, dict)]
    sig = day_signal(rows, now)
    if reader is None and sig.get("state") != "unknown":     # never cache a failed read
        _cache[sym] = (monotonic(), sig)
        if len(_cache) > 500:
            _cache.clear()
    return sig
