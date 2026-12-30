"""Market direction readings for Simmer's market bias (docs/simmer_path_b_spec.md §9.5).

Two sources, both recorded to `market_directions` (90 days), neither computed here:
- rq_breadth — RelativeQs's Nasdaq-100 breadth (share of members up vs yesterday's close),
  read from its `/api/prediction` every 5 min (RQ's own refresh pace). ≥60% up → bullish,
  ≤40% → bearish, else neutral. One row per read.
- matrix — the bias Matrix shows on SPX: in levels mode (production) the level engine's
  combined bias, read through Matrix's own `level_pick.fetch_decision` (cached 5 s);
  otherwise the poller's SPX bias label. Matrix code is only read, never changed. A row
  on each label change and at least every 5 min (so a restart rebuilds the same reading).

Auto mode acts on a SETTLED reading: a new label counts only once it has held 15 min; until
then the last settled one stays (the first reading of the day counts at once). The settled
label and how many times it changed today are kept in memory and rebuilt from today's rows
after a restart. Nothing here decides a trade; `combiner.biased_call` does."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx

from . import simmer_overnight_combiner as combiner
from . import supabase_admin

log = logging.getLogger("edgelane.simmer.direction")

SOURCES = ("rq_breadth", "matrix")
HOLD_SEC = 900                    # a new reading counts once it has held 15 min
RQ_EVERY_SEC = 300                # RelativeQs refreshes breadth every 5 min
STALE_SEC = 1200                  # no reading for 20 min → no auto bias
BREADTH_HI, BREADTH_LO = 0.60, 0.40
MATRIX_SYMBOL = "SPX"             # Matrix decides on SPX only (levels mode); Nasdaq comes from RQ
MATRIX_MAX_AGE = 1200.0
#: Engine mode only: how Matrix's bias is read when Matrix runs in THIS process (role
#: `all`: local runs, the tests). symbol → (its bias dict, when it was last polled).
#: The starter sets it (simmer_boot.start); this module never imports Matrix code. A
#: Simmer-only process has none — and refuses to start in engine mode (simmer_boot.check).
engine_bias: Optional[Callable[[str], tuple[dict, Any]]] = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age(iso: Any, now: datetime) -> float:
    try:
        return (now - datetime.fromisoformat(str(iso).replace("Z", "+00:00"))).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def breadth_label(equal_pct: Optional[float]) -> Optional[str]:
    if equal_pct is None:
        return None
    return "bullish" if equal_pct >= BREADTH_HI else "bearish" if equal_pct <= BREADTH_LO else "neutral"


class Tracker:
    """One source's readings → the settled label (held 15 min) and its changes today."""

    def __init__(self) -> None:
        self.latest: Optional[str] = None       # the last raw reading
        self.latest_at: Optional[datetime] = None
        self.cand: Optional[str] = None
        self.cand_since: Optional[datetime] = None
        self.settled: Optional[str] = None
        self.changes = 0
        self.detail: dict = {}

    def observe(self, label: Optional[str], at: datetime, detail: dict | None = None) -> None:
        if label not in combiner.BIAS_LABELS:
            return
        if self.latest_at is not None and (at - self.latest_at).total_seconds() > STALE_SEC:
            # back after a gap: start over like the start of the day — never revive an
            # hours-old settled reading the current one may disagree with
            self.settled = self.cand = self.cand_since = None
        self.latest, self.latest_at, self.detail = label, at, detail or {}
        if label != self.cand:
            self.cand, self.cand_since = label, at
        if self.settled is None:
            self.settled = label                     # the first reading counts at once
        elif self.cand != self.settled and (at - self.cand_since).total_seconds() >= HOLD_SEC:
            self.settled = self.cand
            self.changes += 1

    def view(self, now: datetime) -> dict:
        fresh = self.latest_at is not None and (now - self.latest_at).total_seconds() <= STALE_SEC
        return {"settled": self.settled if fresh else None, "latest": self.latest,
                "at": self.latest_at.isoformat() if self.latest_at else None,
                "changes": self.changes, "detail": self.detail}


MATRIX_EVERY_SEC = 300           # a matrix row on each change and at least every 5 min
_state: dict[str, Any] = {"session": None, "trk": {s: Tracker() for s in SOURCES},
                          "rq_at": None, "mx_at": None}


def reset(session: Optional[str] = None) -> None:
    _state.update(session=session, trk={s: Tracker() for s in SOURCES}, rq_at=None, mx_at=None)


async def _save(row: dict) -> bool:
    """One reading row (a record — the trackers never read it back except after a restart)."""
    return await supabase_admin.insert_row("market_directions", row)


async def ensure_loaded(session: str) -> None:
    """New day → fresh trackers; after a restart, today's rows rebuild them."""
    if _state["session"] == session:
        return
    rows = await supabase_admin.select_many(
        "market_directions", "at,source,label,equal_pct,cap_pct,symbol,score",
        {"session_date": f"eq.{session}"}, order="at.asc", limit=5000)
    if rows is None:
        # unreadable: run on fresh trackers for now and try the rebuild again next tick
        if _state.get("pending") != session:
            reset(None)
            _state["pending"] = session
        return
    reset(session)
    _state["pending"] = None
    for r in rows:
        try:
            at = datetime.fromisoformat(str(r["at"]).replace("Z", "+00:00"))
            trk = _state["trk"][r["source"]]
        except (KeyError, TypeError, ValueError) as e:
            log.warning("[direction] skipped an unreadable reading row: %s", e)
            continue
        trk.observe(r.get("label"), at, _detail(r))
        _state["rq_at" if r["source"] == "rq_breadth" else "mx_at"] = at


def _detail(r: dict) -> dict:
    keys = ("equal_pct", "cap_pct", "advancers", "decliners", "measured", "state", "symbol", "score")
    return {k: r.get(k) for k in keys if r.get(k) is not None}


async def matrix_reading(now: datetime | None = None) -> Optional[dict]:
    """The bias Matrix shows on SPX right now (read-only), or None.
    Levels mode: the level engine's combined bias — None when the level engine is
    unreachable (Matrix shows nothing then either). Engine mode: the poller's SPX label."""
    from . import level_pick, level_view
    from .config import get_settings
    settings = get_settings()
    if level_view.levels_mode(settings):
        dec = await level_pick.fetch_decision(settings, MATRIX_SYMBOL)
        b = (dec or {}).get("bias") if isinstance(dec, dict) else None
        if isinstance(b, dict) and b.get("bias_label") in combiner.BIAS_LABELS:
            return {"label": b["bias_label"], "symbol": MATRIX_SYMBOL,
                    "score": b.get("directional_score")}
        return None
    if engine_bias is None:                    # no Matrix in this process
        return None
    now = now or _now()
    bias, polled_at = engine_bias(MATRIX_SYMBOL)
    bias = bias or {}
    label = bias.get("bias_label")
    if label in combiner.BIAS_LABELS and \
            0 <= _age(polled_at, now) <= MATRIX_MAX_AGE:
        return {"label": label, "symbol": MATRIX_SYMBOL, "score": bias.get("directional_score")}
    return None


async def fetch_breadth() -> Optional[dict]:
    """RelativeQs's live Nasdaq-100 breadth (`/api/prediction` → breadth), or None."""
    base = await supabase_admin.get_app_config("relativeqs_api_base")
    token = await supabase_admin.get_app_config("relativeqs_api_token")
    if not base:
        return None
    try:
        async with httpx.AsyncClient(timeout=5) as c:     # never hold up the alert loop
            r = await c.get(f"{str(base).rstrip('/')}/api/prediction",
                            headers={"Authorization": f"Bearer {token}"} if token else {})
        if r.status_code != 200:
            log.warning("[direction] RelativeQs breadth -> HTTP %s", r.status_code)
            return None
        b = (r.json() or {}).get("breadth") or {}
    except Exception as e:                                  # noqa: BLE001
        log.warning("[direction] RelativeQs breadth read failed: %s", e)
        return None
    return b if b.get("status") == "ok" and b.get("equal_weight_pct") is not None else None


async def tick(session: str, now: datetime | None = None) -> int:
    """One pass while the market is open: record Matrix's label when it changes and RQ's
    breadth every 5 min, and advance both trackers. Returns rows written."""
    now = now or _now()
    await ensure_loaded(session)
    wrote = 0
    m = await matrix_reading(now)
    if m:
        trk = _state["trk"]["matrix"]
        mx_at = _state["mx_at"]
        due = (m["label"] != trk.latest or mx_at is None
               or (now - mx_at).total_seconds() >= MATRIX_EVERY_SEC - 5)
        trk.observe(m["label"], now, {"symbol": m["symbol"], "score": m["score"]})
        if due:
            _state["mx_at"] = now
            if await _save({"session_date": session, "at": now.isoformat(), "source": "matrix",
                            "label": m["label"], "symbol": m["symbol"], "score": m["score"]}):
                wrote += 1
    rq_at = _state["rq_at"]
    if rq_at is None or (now - rq_at).total_seconds() >= RQ_EVERY_SEC - 5:
        _state["rq_at"] = now                       # a failed read also waits a full interval
        b = await fetch_breadth()
        if b:
            eq = float(b["equal_weight_pct"])
            row = {"session_date": session, "at": now.isoformat(), "source": "rq_breadth",
                   "label": breadth_label(eq), "equal_pct": round(eq, 4),
                   "cap_pct": round(float(b.get("cap_weight_pct") or 0), 4),
                   "advancers": b.get("advancers"), "decliners": b.get("decliners"),
                   "measured": b.get("measured"), "state": b.get("breadth_state")}
            _state["trk"]["rq_breadth"].observe(row["label"], now, _detail(row))
            if await _save(row):
                wrote += 1
    return wrote


def settled(source: str, now: datetime | None = None) -> Optional[str]:
    trk = _state["trk"].get(source)
    return trk.view(now or _now())["settled"] if trk else None


def changes(source: str) -> int:
    trk = _state["trk"].get(source)
    return trk.changes if trk else 0


def snapshot(now: datetime | None = None) -> dict:
    now = now or _now()
    return {s: _state["trk"][s].view(now) for s in SOURCES}
