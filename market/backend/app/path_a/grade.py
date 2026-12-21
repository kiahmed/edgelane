"""Grading — the trust loop (spec §10, §5C TCA row).

Every `go` / `watch` Decision and every paper trade is graded at +15 / +30 /
+60 min and the close, from 1-minute bars of the underlying (injected):
- **direction right?** (a move inside the flat band counts as not right),
- **size vs predicted** (signed move in the called direction ÷ expected move),
- **MFE / MAE** (max favourable / adverse excursion, % from the reference price),
- **time-to-move** (minutes until the favourable excursion first reaches half
  the expected move, or a fixed floor when none was given);
trades add: realised %, captured ratio (realised ÷ max gain while held),
captured vs available (÷ max gain seen at all), premium return at the horizon,
and slippage vs mid.

Look-ahead safety: only bars that START at/after the decision (or fill) time
count, and a horizon's end price is the close of the last bar that ENDS by it —
so no grade uses a price from before the call or after the horizon.

Pure except `write_grades` (one call into the injected store). No Path B imports.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from app.path_a.contracts import Bar, Decision

ET = ZoneInfo("America/New_York")
BAR = timedelta(minutes=1)
HORIZONS: tuple[tuple[str, Optional[int]], ...] = (
    ("15m", 15), ("30m", 30), ("60m", 60), ("close", None))
GRADED_STATES = ("go", "watch")

GRADE_DEFAULTS: dict = {
    "flat_band_pct": 0.10,           # |move| below this → "flat", not a hit
    "move_frac_of_expected": 0.5,    # time-to-move: half the expected move …
    "move_floor_pct": 1.0,           # … or this when no expected move was given
}


def default_close(ts: datetime) -> datetime:
    """16:00 ET on the day of `ts` (the loop passes the half-day close instead)."""
    local = ts.astimezone(ET)
    return datetime.combine(local.date(), time(16, 0), tzinfo=ET)


def horizon_end(t0: datetime, minutes: Optional[int], close_ts: datetime
                ) -> tuple[datetime, bool]:
    """(end, capped): t0 + minutes, capped at the close; 'close' → the close."""
    if minutes is None:
        return close_ts, False
    end = t0 + timedelta(minutes=minutes)
    return (close_ts, True) if end > close_ts else (end, False)


def due_horizons(t0: datetime, now: datetime, close_ts: Optional[datetime] = None,
                 done: Iterable[str] = ()) -> list[str]:
    """Horizons whose end has passed and that aren't graded yet (for the loop)."""
    close_ts = close_ts or default_close(t0)
    seen = set(done)
    return [h for h, m in HORIZONS
            if h not in seen and now >= horizon_end(t0, m, close_ts)[0]]


def ref_price_at(bars: Sequence[Bar], t0: datetime) -> Optional[float]:
    """Close of the last bar that ended by t0; else the open of the first bar
    after it (a call made before the first print of the day)."""
    before = [b for b in bars if b.ts + BAR <= t0]
    if before:
        return max(before, key=lambda b: b.ts).close
    after = [b for b in bars if b.ts >= t0]
    return min(after, key=lambda b: b.ts).open if after else None


def _sign(direction: Optional[str]) -> int:
    return 1 if direction == "up" else -1 if direction == "down" else 0


def grade_move(direction: Optional[str], expected_move_pct: Optional[float],
               bars: Sequence[Bar], t0: datetime, end: datetime, ref_price: float,
               settings: Optional[dict] = None) -> dict:
    """Underlying grade for one horizon: move, direction right, size ratio,
    MFE/MAE (signed in the called direction; 'none' grades as if 'up'),
    time-to-move."""
    s = {**GRADE_DEFAULTS, **(settings or {})}
    win = sorted((b for b in bars if b.ts >= t0 and b.ts + BAR <= end), key=lambda b: b.ts)
    out: dict[str, Any] = {"move_pct": None, "direction_right": None, "size_ratio": None,
                           "mfe_pct": None, "mae_pct": None, "time_to_move_min": None,
                           "n_bars": len(win), "end_price": None}
    if not win or not ref_price or ref_price <= 0:
        return out
    sg = _sign(direction)
    end_px = win[-1].close
    move = (end_px / ref_price - 1) * 100
    out["end_price"] = end_px
    out["move_pct"] = round(move, 4)
    if sg:
        out["direction_right"] = (move * sg) > s["flat_band_pct"]
        if expected_move_pct:
            out["size_ratio"] = round(move * sg / abs(expected_move_pct), 4)
    k = sg or 1
    hi = max(b.high for b in win)
    lo = min(b.low for b in win)
    up_ex, dn_ex = (hi / ref_price - 1) * 100, (lo / ref_price - 1) * 100
    mfe, mae = (up_ex, dn_ex) if k > 0 else (-dn_ex, -up_ex)
    out["mfe_pct"] = round(max(mfe, 0.0), 4)
    out["mae_pct"] = round(min(mae, 0.0), 4)
    thr = (abs(expected_move_pct) * s["move_frac_of_expected"] if expected_move_pct
           else s["move_floor_pct"])
    thr = max(thr, s["flat_band_pct"])
    for b in win:
        fav = ((b.high / ref_price - 1) * 100 if k > 0 else (1 - b.low / ref_price) * 100)
        if fav >= thr:
            out["time_to_move_min"] = round((b.ts + BAR - t0).total_seconds() / 60, 2)
            break
    return out


def _iso(x):
    return x.isoformat() if isinstance(x, (datetime, date)) else x


def signal_id(decision: Decision) -> str:
    """Deterministic id for a decision (pa_signals has no id in the contract)."""
    return f"{decision.ticker}|{decision.ts.isoformat()}|{decision.rule_version}"


def grade_signal(decision: Decision, bars: Sequence[Bar], *, now: datetime,
                 ref_price: Optional[float] = None, close_ts: Optional[datetime] = None,
                 subject_id: Optional[str] = None, shadow: bool = True,
                 done: Iterable[str] = (), settings: Optional[dict] = None) -> list[dict]:
    """pa_grades rows for one go/watch decision, for every horizon due at `now`
    and not in `done`. Other states → []."""
    if decision.state not in GRADED_STATES:
        return []
    t0 = decision.ts
    close_ts = close_ts or default_close(t0)
    ref = ref_price if ref_price else ref_price_at(bars, t0)
    rows = []
    for h in due_horizons(t0, now, close_ts, done):
        m = dict(HORIZONS)[h]
        end, capped = horizon_end(t0, m, close_ts)
        g = grade_move(decision.direction, decision.expected_move_pct, bars, t0, end,
                       ref or 0.0, settings)
        rows.append({
            "subject_kind": "signal", "subject_id": subject_id or signal_id(decision),
            "ticker": decision.ticker, "horizon": h, "graded_at": _iso(now),
            "direction_right": g["direction_right"], "move_pct": g["move_pct"],
            "predicted_move_pct": decision.expected_move_pct,
            "size_ratio": g["size_ratio"], "mfe_pct": g["mfe_pct"], "mae_pct": g["mae_pct"],
            "time_to_move_min": g["time_to_move_min"],
            "realised_pct": None, "captured_ratio": None, "slippage_vs_mid": None,
            "detail": {
                "state": decision.state, "direction": decision.direction,
                "conviction": decision.conviction, "character": decision.character,
                "rule_version": decision.rule_version, "shadow": shadow,
                "ref_price": ref, "end_price": g["end_price"], "n_bars": g["n_bars"],
                "t0": _iso(t0), "end": _iso(end), "horizon_capped": capped,
                "no_data": g["move_pct"] is None,
            },
        })
    return rows


def _trade_row(trade: Any) -> Mapping:
    if hasattr(trade, "to_row"):
        return trade.to_row()
    if is_dataclass(trade):
        return asdict(trade)
    return trade


def _dt(x) -> Optional[datetime]:
    if x is None or isinstance(x, datetime):
        return x
    return datetime.fromisoformat(str(x).replace("Z", "+00:00"))


def premium_at(path: Sequence[tuple[datetime, float]], end: datetime) -> Optional[float]:
    pts = [p for t, p in path if t <= end]
    return pts[-1] if pts else None


def grade_trade(trade: Any, bars: Sequence[Bar], *, now: datetime,
                close_ts: Optional[datetime] = None, ref_price: Optional[float] = None,
                done: Iterable[str] = (), settings: Optional[dict] = None) -> list[dict]:
    """pa_grades rows for one paper trade (PaperTrade or its row) — the
    underlying's grade from the fill, the premium's return at each horizon, and
    the trade's realised %, captured ratios and slippage vs mid (once closed)."""
    r = _trade_row(trade)
    t0 = _dt(r["opened_at"])
    close_ts = close_ts or _dt(r.get("session_close")) or default_close(t0)
    dec = r.get("decision") or {}
    direction = r.get("direction") or dec.get("direction")
    expected = dec.get("expected_move_pct")
    ref = ref_price if ref_price else ref_price_at(bars, t0)
    entry = float(r.get("entry_premium") or 0.0)
    path = [(_dt(t), float(p)) for t, p in r.get("premium_path") or []]
    closed = r.get("status") == "closed"
    tca = r.get("tca") or {}
    realised = r.get("realised_pct") if closed else None
    avail = r.get("max_available_pct")
    cva = (round(realised / avail, 4) if closed and realised is not None and avail
           and avail > 0 else None)
    rows = []
    for h in due_horizons(t0, now, close_ts, done):
        m = dict(HORIZONS)[h]
        end, capped = horizon_end(t0, m, close_ts)
        g = grade_move(direction, expected, bars, t0, end, ref or 0.0, settings)
        held = [p for t, p in path if t <= end]
        p_end = premium_at(path, end)
        prem = {
            "premium_ret_pct": (round(p_end / entry - 1, 6) if p_end is not None and entry
                                else None),
            "premium_mfe_pct": round(max(held) / entry - 1, 6) if held and entry else None,
            "premium_mae_pct": round(min(held) / entry - 1, 6) if held and entry else None,
        }
        rows.append({
            "subject_kind": "trade", "subject_id": str(r["trade_id"]),
            "ticker": r.get("ticker"), "horizon": h, "graded_at": _iso(now),
            "direction_right": g["direction_right"], "move_pct": g["move_pct"],
            "predicted_move_pct": expected, "size_ratio": g["size_ratio"],
            "mfe_pct": g["mfe_pct"], "mae_pct": g["mae_pct"],
            "time_to_move_min": g["time_to_move_min"],
            "realised_pct": realised,
            "captured_ratio": r.get("captured_ratio") if closed else None,
            "slippage_vs_mid": tca.get("slippage_vs_mid"),
            "detail": {
                **prem, "status": r.get("status"), "exit_reason": r.get("exit_reason"),
                "play_type": r.get("play_type"), "event_type": r.get("event_type"),
                "entry_premium": entry, "max_gain_pct": r.get("max_gain_pct"),
                "max_available_pct": avail, "captured_vs_available": cva,
                "net_usd": r.get("net_usd") if closed else None, "shadow": r.get("shadow"),
                "ref_price": ref, "end_price": g["end_price"], "n_bars": g["n_bars"],
                "t0": _iso(t0), "end": _iso(end), "horizon_capped": capped,
                "tca": {k: _iso(v) for k, v in tca.items()},
            },
        })
    return rows


def summarize(rows: Sequence[Mapping], horizon: str = "60m") -> dict:
    """Track record at one horizon: n, hit rate, mean size ratio, mean MFE/MAE,
    mean realised and captured (trades). For the status/UI and calibration."""
    rs = [r for r in rows if r.get("horizon") == horizon]

    def mean(key):
        xs = [r[key] for r in rs if r.get(key) is not None]
        return round(sum(xs) / len(xs), 4) if xs else None
    hits = [r["direction_right"] for r in rs if r.get("direction_right") is not None]
    return {"horizon": horizon, "n": len(rs),
            "hit_rate": round(sum(hits) / len(hits), 4) if hits else None,
            "size_ratio": mean("size_ratio"), "mfe_pct": mean("mfe_pct"),
            "mae_pct": mean("mae_pct"), "time_to_move_min": mean("time_to_move_min"),
            "realised_pct": mean("realised_pct"), "captured_ratio": mean("captured_ratio")}


async def write_grades(store: Any, rows: Sequence[dict]) -> bool:
    """Persist rows through intake's store (`insert_grades`, upsert on
    (subject_kind, subject_id, horizon)). No store or no rows → nothing written."""
    if store is None or not rows:
        return False if store is None else True
    return bool(await store.insert_grades(list(rows)))
