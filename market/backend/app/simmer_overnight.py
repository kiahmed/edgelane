"""Overnight-movers orchestration (docs/simmer.md → "Overnight movers").

Ties the pieces together:
  * `simmer_relativeqs.fetch_movers` — the pre-open board,
  * `simmer_premium_tracker` — the pure strike/verdict math,
  * `public.simmer_overnight` — the shared, user-agnostic analysis state,
  * `public.simmer_watchlist` — the per-user import (badged RQ).

Two entry points, both best-effort (never raise, never block the sweep):
  * `run_import(provider)` — fired ONCE at 09:25 ET: fetch movers, keep the ≥2%
    Simmer-eligible ones, snapshot each name's FROZEN baseline + a one-line
    thesis, and upsert them into every opted-in user's watchlist (override, not
    skip, on a duplicate).
  * `refresh_analysis(provider)` — fired each sweep after the open: re-read the
    same strikes live and recompute the one verdict per name.

The baseline (last-night close, captured once at 9:25) is NEVER recaptured once
set — table 1 is immutable; only `latest`/`verdict` move.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from . import simmer_config, simmer_premium_tracker as pt, simmer_relativeqs, supabase_admin

log = logging.getLogger("edgelane.simmer.overnight")

_ET = ZoneInfo("America/New_York")
MIN_GAP = 0.02                       # ignore anything that moved < 2% overnight


def session_date() -> str:
    """Today's ET trading date (the key that scopes a day's overnight analysis)."""
    return datetime.now(_ET).date().isoformat()


def eligible_movers(movers: list[dict], min_gap: float = MIN_GAP) -> list[dict]:
    """Keep whatever RelativeQs surfaces that cleared the 2% floor and is
    Simmer-tradeable — import the moving names, NOT a pre-configured subset.

    We trust RelativeQs as the Nasdaq-100 universe source (it's our sibling app).
    The injection/flood defense is at ingestion (`normalize_movers`: strict
    ^[A-Z]{1,6}$ symbol format, finite gap, 100-row cap) — NOT a membership
    allowlist, which would defeat the feature's purpose. A name Simmer has no
    per-ticker row for just uses the base rule (works for any liquid name).

    Drops here: sub-2% moves, blocked index products (SPX/NDX/RUT/DJX/VIX —
    Simmer can't trade them), and names a per-ticker rule marks ineligible."""
    out = []
    blocked = simmer_config.blocked_tickers()
    for m in movers or []:
        sym = str(m.get("symbol") or "").upper()
        if not sym or abs(float(m.get("gap") or 0.0)) < min_gap:
            continue
        if sym in blocked or not simmer_config.ticker_rule(sym).get("eligible", True):
            continue
        out.append(m)
    return out


def _templated_thesis(symbol: str, gap: float, direction: str, crowd: str | None) -> str:
    pct = abs(gap) * 100.0
    peer = ("sector-wide" if crowd in ("sector_wide", "with_market")
            else "an isolated" if crowd in ("lone", "against_market") else "a")
    return f"${symbol} gapped {direction} {pct:.1f}% overnight in {peer} move."


async def research_thesis(symbol: str, gap: float, direction: str, crowd: str | None = None,
                          summarize: Optional[Callable[..., Any]] = None,
                          headlines: Optional[list[str]] = None) -> str:
    """A ONE-LINE 'why it moved'. Seam: when a `summarize` callable (Gemini with
    Google-Search grounding, prose-only) is injected, use it; else fold the top
    overnight headline in; else a factual templated line. Best-effort → the
    templated line on any failure. Never feeds scoring (Simmer's prose-only rule)."""
    base = _templated_thesis(symbol, gap, direction, crowd)
    try:
        if summarize is not None:
            out = summarize(symbol=symbol, gap=gap, direction=direction, headlines=headlines)
            out = await out if hasattr(out, "__await__") else out
            if out:
                return str(out).strip().splitlines()[0][:240]
        if headlines:
            return f"{base} Top headline: {str(headlines[0])[:160]}"
    except Exception:                       # noqa: BLE001 — best-effort narration
        log.warning("[overnight] thesis research failed for %s", symbol)
    return base


async def capture_baseline(provider, symbol: str, expiration: str, direction: str) -> dict:
    """Snapshot the strikes toward the move + their last-night-close premiums and
    the underlying level. Called ONCE at 9:25 (market closed → quotes are the
    prior close). Returns {} on any data failure."""
    try:
        chain = await provider.chain(symbol, expiration)
    except Exception as e:                   # noqa: BLE001
        log.warning("[overnight] baseline chain failed for %s: %s", symbol, e)
        return {}
    spot = None
    try:
        spot = (await provider.quote(symbol)).get("last")
    except Exception:                        # noqa: BLE001
        pass
    if not spot:
        return {}
    side = pt.toward_move_side(direction)
    strikes = pt.pick_strikes(float(spot), chain, direction)
    if not strikes:
        return {}
    # Opposite (reversal) side — picked + snapshotted from the SAME chain (zero extra
    # calls) so the two-sided skew is available all session.
    opp_side = pt.opposite_move_side(direction)
    opp_strikes = pt.pick_strikes_opposite(float(spot), chain, direction)
    return {
        "side": side,
        "strikes": strikes,
        "baseline": pt.premium_map(chain, strikes, side),
        "spot_baseline": float(spot),
        "opp_side": opp_side,
        "opp_strikes": opp_strikes,
        "opp_baseline": pt.premium_map(chain, opp_strikes, opp_side) if opp_strikes else {},
    }


async def refresh_live(provider, symbol: str, expiration: str,
                       strikes: list[float], side: str,
                       opp_strikes: list[float] | None = None,
                       opp_side: str | None = None) -> dict:
    """Re-read the SAME strikes live (premium + volume) + the live underlying. Also
    maps the OPPOSITE-side strikes off the same chain (free) for the two-sided skew."""
    try:
        chain = await provider.chain(symbol, expiration)
    except Exception as e:                   # noqa: BLE001
        log.warning("[overnight] live chain failed for %s: %s", symbol, e)
        return {}
    spot_now = None
    try:
        spot_now = (await provider.quote(symbol)).get("last")
    except Exception:                        # noqa: BLE001
        pass
    return {
        "latest": pt.premium_map(chain, strikes, side),
        "volume": pt.volume_map(chain, strikes, side),
        "spot_now": float(spot_now) if spot_now else None,
        "opp_latest": (pt.premium_map(chain, opp_strikes, opp_side)
                       if opp_strikes and opp_side else {}),
    }


async def _next_expiry(provider, symbol: str) -> Optional[str]:
    """The NEXT AVAILABLE listed expiry (nearest Friday after today), NOT the
    engine's DTE-gated pick. An overnight gap play lives in the near weekly, and
    the user wants RQ names pinned to the same near expiry they pin by hand — not
    pushed out to ~30 DTE because the engine's dte_min (7) skips this Friday."""
    try:
        exps = await provider.expirations(symbol)
    except Exception:                        # noqa: BLE001
        return None
    today = datetime.now(_ET).date().isoformat()
    future = sorted({str(e)[:10] for e in (exps or []) if e and str(e)[:10] > today})
    return future[0] if future else None


async def _ensure_overnight_row(provider, mover: dict, expiration: str, session: str,
                                summarize=None) -> tuple[bool, bool]:
    """Create/advance the user-agnostic analysis row. Returns (captured, created):
      * `captured` — a usable FROZEN baseline now exists (freshly snapshotted this
        pass or already present). Drives the "full board landed" gate.
      * `created`  — a NEW row (PENDING or captured) was first written THIS pass.
        The caller imports the name into watchlists exactly once, on this signal,
        so a per-minute retry never re-inserts a name a user has since deleted.

    The roster must follow RelativeQs, NOT the option feed: pre-open the front-weekly
    chain often has no quotes yet, so the premium baseline can't be captured. We do
    NOT drop the name for that — a PENDING row (dir/gap/crowd/thesis, empty baseline)
    is planted so the name lands on the list now, and the baseline is captured on a
    later pass once bid/ask go live (at the open). The baseline, once set, is immutable."""
    sym = mover["symbol"]
    existing = await supabase_admin.get_simmer_overnight(sym, expiration, session)
    if existing and existing.get("baseline"):
        return True, False                    # baseline is immutable, already have it
    thesis = await research_thesis(sym, mover["gap"], mover["dir"], mover.get("crowd"),
                                   summarize=summarize)
    snap = await capture_baseline(provider, sym, expiration, mover["dir"])
    if not snap:
        # No quotes yet (pre-open weekly) — plant/refresh a PENDING row so the name
        # still shows; the baseline fills in on a later pass. Never blocks the import.
        await supabase_admin.upsert_simmer_overnight({
            "symbol": sym, "expiration": expiration, "session_date": session,
            "dir": mover["dir"], "gap": float(mover["gap"]),
            "crowd": mover.get("crowd"), "thesis": thesis,
        })
        return False, existing is None        # created only when the row is brand-new
    verdict = pt.analyze(direction=mover["dir"], crowd=mover.get("crowd"),
                         gap=float(mover["gap"]), baseline=snap["baseline"], latest=None,
                         spot_baseline=snap["spot_baseline"])
    await supabase_admin.upsert_simmer_overnight({
        "symbol": sym, "expiration": expiration, "session_date": session,
        "dir": mover["dir"], "gap": float(mover["gap"]), "crowd": mover.get("crowd"),
        "thesis": thesis, "strikes": snap["strikes"], "side": snap["side"],
        "baseline": snap["baseline"], "spot_baseline": snap["spot_baseline"],
        "latest": {}, "verdict": verdict,
        # Opposite (reversal) side — immutable baseline captured now; `latest` fills live.
        "opp": {"side": snap.get("opp_side"), "strikes": snap.get("opp_strikes") or [],
                "baseline": snap.get("opp_baseline") or {}, "latest": {}},
    })
    # `created` only when THIS pass first wrote the row (no pending row existed before),
    # so a pending→captured upgrade doesn't re-fire the one-time watchlist import.
    return True, existing is None


async def _upsert_watchlist_rq(user_id: str, mover: dict, expiration: str) -> None:
    """Attach the overnight overlay to the user's watchlist for this name.

    NON-DESTRUCTIVE on a row the user already owns: if the name is already on
    their list, ONLY merge `overrides.overnight` — never touch their chosen
    expiration, their active flag, or flip source 'user'→'rq' (that would lose
    their pinned expiry, re-activate a name they switched off, and make a later
    'remove rq rows' cleanup delete their own row). A brand-new name is inserted
    as source='rq', pinned to the next expiry."""
    sym = mover["symbol"]
    existing = await supabase_admin.get_watchlist_row(user_id, sym)
    overnight = {
        "gap": float(mover["gap"]), "dir": mover["dir"], "crowd": mover.get("crowd"),
        "imported_at": datetime.now(timezone.utc).isoformat(),
    }
    if existing:
        overrides = dict(existing.get("overrides") or {})
        overrides["overnight"] = overnight
        # Only `overrides` in the payload → on-conflict updates ONLY that column;
        # active / source are left exactly as the user had them. EXCEPTION: if the
        # row has NO expiration pinned (it would sit "pending" forever with no
        # chain to evaluate), auto-assign the overnight's next-available expiry so
        # it gets a readiness card — without clobbering a user's deliberate pin.
        payload = {"user_id": user_id, "symbol": sym, "overrides": overrides}
        if not existing.get("expiration"):
            payload["expiration"] = expiration
        await supabase_admin.upsert_row("simmer_watchlist", payload,
                                        on_conflict="user_id,symbol")
    else:
        await supabase_admin.upsert_row("simmer_watchlist", {
            "user_id": user_id, "symbol": sym, "expiration": expiration,
            "active": True, "source": "rq", "overrides": {"overnight": overnight},
        }, on_conflict="user_id,symbol")


async def run_import(provider, *, summarize=None) -> dict:
    """The 09:25 ET pre-open job. Best-effort; returns a small summary dict."""
    from .config import get_settings
    base = await supabase_admin.get_app_config("relativeqs_api_base") \
        or getattr(get_settings(), "relativeqs_api_base", None)
    token = await supabase_admin.get_app_config("relativeqs_api_token")   # optional, future
    board = await simmer_relativeqs.fetch_movers(base, token)    # the RAW normalized board
    movers = eligible_movers(board)                             # the ≥2%, tradeable subset
    if not movers:
        return {"movers": 0, "imported": 0, "analyzed": 0}
    # Toggle 1: import EVERY mover into these users' watchlists (adds new names).
    import_users = await supabase_admin.users_with_overnight_import() or []
    # Toggle 2 (default ON): for these users, analyze ONLY movers they ALREADY
    # watch — the intersection of their watchlist and today's RQ board. Never
    # imports a new name; only attaches the overnight overlay to an existing row.
    analyze_users = [u for u in (await supabase_admin.users_with_overnight_analyze_all() or [])
                     if u not in set(import_users)]
    session = session_date()
    imported = 0
    analyzed = 0
    rows = 0
    placed = 0
    for m in movers:
        exp = await _next_expiry(provider, m["symbol"])
        if not exp:
            continue                           # no listed options at all — nothing to pin
        # The analysis row is user-agnostic. It lands as a PENDING row immediately
        # (roster follows RQ) and upgrades to a captured baseline on a later pass once
        # quotes go live — the import is NEVER blocked on the option feed.
        captured, created = await _ensure_overnight_row(provider, m, exp, session,
                                                        summarize=summarize)
        placed += 1                            # a row now exists (captured OR pending)
        if captured:
            rows += 1
        if created:
            # First time this name is seen today → add to the roster exactly once.
            for uid in import_users:                   # toggle 1 — import the name
                await _upsert_watchlist_rq(uid, m, exp)
                imported += 1
            for uid in analyze_users:                  # toggle 2 — intersection only
                if await supabase_admin.get_watchlist_row(uid, m["symbol"]):
                    # Non-destructive: _upsert_watchlist_rq only merges overrides.overnight
                    # on an existing row — never adds a name, never touches gate scoring.
                    await _upsert_watchlist_rq(uid, m, exp)
                    analyzed += 1
        else:
            # Already on the roster today → refresh the moving fields (gap/dir/crowd, with
            # dir-flip side-safety for a captured row; a plain field update for a still-
            # pending one). The pending→captured upgrade itself is handled in
            # _ensure_overnight_row. Never re-import.
            await _refresh_overnight_mover(provider, m, exp, session, summarize=summarize)
    # Roster follows RelativeQs: a name that has FALLEN OFF today's board is pruned so
    # the list tracks RQ between pulls. Prune against the RAW board (every symbol RQ
    # still surfaces), NOT the ≥2% eligible subset — else a name whose pre-open gap
    # merely dips under 2% on one pass would be pruned, and its kept overnight row would
    # then block a re-import when it crosses back. Safe because the `if not movers`
    # early-return above guarantees we never prune on a transient empty/failed fetch.
    pruned = await prune_dropped_movers({str(m.get("symbol") or "").upper() for m in board})
    log.info("[overnight] import: %d movers, %d placed (%d captured), %d imported, %d analyzed "
             "(intersection), pruned %s", len(movers), placed, rows, imported, analyzed, pruned)
    # `placed` = movers that now have a row (captured OR pending). The loop uses it to
    # mark the snapshot complete and FREEZE the roster at the open — a pending row that
    # can't capture pre-open (empty weekly chain) no longer holds the import window open
    # past 9:30, which is what let the post-open re-prune drop names RQ's live API sheds.
    return {"movers": len(movers), "rows": rows, "placed": placed, "imported": imported,
            "analyzed": analyzed, "import_users": len(import_users),
            "analyze_users": len(analyze_users), **pruned}


async def _refresh_overnight_mover(provider, mover: dict, expiration: str, session: str,
                                   *, summarize=None) -> None:
    """Pre-open re-fetch: refresh today's overnight row from the latest RQ board (gap/
    dir/crowd move until the open). Best-effort.

    SIDE SAFETY: the baseline strikes/premiums were captured on the toward-move side for
    the ORIGINAL direction. If RQ flips the direction (up→down) pre-open, a bare gap
    update would leave the row saying "down" while its strikes sit on the "up" side — the
    verdict would then read the wrong side. So:
      * dir unchanged → partial upsert of gap + crowd only (baseline stays valid);
      * dir FLIPPED → RE-CAPTURE the baseline + opposite side for the new direction
        (pre-market quotes are still the prior close, so this is valid), and recompute
        the baseline-only verdict. On a capture failure, leave the consistent old row."""
    sym = mover["symbol"]
    try:
        existing = await supabase_admin.get_simmer_overnight(sym, expiration, session)
        if not existing:
            return
        if not existing.get("baseline"):
            # PENDING row (no frozen baseline captured yet) — no side-safety concern,
            # so just keep the moving fields current. The baseline capture itself is
            # retried in _ensure_overnight_row on each pass until quotes go live.
            await supabase_admin.upsert_simmer_overnight({
                "symbol": sym, "expiration": expiration, "session_date": session,
                "dir": mover["dir"], "gap": float(mover["gap"]), "crowd": mover.get("crowd"),
            })
            return
        if str(existing.get("dir") or "").lower() == str(mover["dir"]).lower():
            await supabase_admin.upsert_simmer_overnight({
                "symbol": sym, "expiration": expiration, "session_date": session,
                "dir": mover["dir"], "gap": float(mover["gap"]), "crowd": mover.get("crowd"),
            })
            return
        # direction flipped pre-open → re-capture the baseline for the NEW side
        snap = await capture_baseline(provider, sym, expiration, mover["dir"])
        if not snap:
            log.warning("[overnight] %s flipped dir pre-open but re-capture failed — "
                        "keeping the original side", sym)
            return
        verdict = pt.analyze(direction=mover["dir"], crowd=mover.get("crowd"),
                             gap=float(mover["gap"]), baseline=snap["baseline"], latest=None,
                             spot_baseline=snap["spot_baseline"])
        await supabase_admin.upsert_simmer_overnight({
            "symbol": sym, "expiration": expiration, "session_date": session,
            "dir": mover["dir"], "gap": float(mover["gap"]), "crowd": mover.get("crowd"),
            "strikes": snap["strikes"], "side": snap["side"],
            "baseline": snap["baseline"], "spot_baseline": snap["spot_baseline"],
            "opp": {"side": snap.get("opp_side"), "strikes": snap.get("opp_strikes") or [],
                    "baseline": snap.get("opp_baseline") or {}, "latest": {}},
            "latest": {}, "verdict": verdict,
        })
        log.info("[overnight] %s flipped to %s pre-open — re-captured baseline for the new side",
                 sym, mover["dir"])
    except Exception:                          # noqa: BLE001 — best-effort
        log.warning("[overnight] pre-open refresh failed for %s", sym)


async def prune_dropped_movers(board_symbols: set[str]) -> dict:
    """Remove names no longer on today's RQ board from the roster, so the list tracks
    RelativeQs between pulls (product decision: Simmer's roster mirrors RQ). For a
    dropped name: DELETE its source='rq' watchlist rows, and STRIP the overnight
    overlay from a user-owned row — the SAME split as the EOD reset. The frozen
    simmer_overnight analysis row is deliberately kept as history. A user's own
    non-mover names are never touched. Best-effort; returns a small summary.

    `board_symbols` is the RAW normalized RQ board (every symbol RQ surfaced, BEFORE
    the ≥2% / blocked filter) — so a name that merely dips under the 2% import floor
    but is still on RQ's board is NOT pruned. Caller MUST pass this only from a
    CONFIRMED board read — a transient empty/failed RQ fetch must not reach here
    (run_import's early return guards that), or an empty set would prune every RQ
    name on the list."""
    rows = await supabase_admin.select_many(
        "simmer_watchlist", "user_id,symbol,source,overrides", {}) or []
    dropped_rq = sorted({str(r.get("symbol")).upper() for r in rows
                         if r.get("source") == "rq"
                         and str(r.get("symbol")).upper() not in board_symbols})
    deleted = stripped = 0
    if dropped_rq:
        # Symbols are ingestion-validated (^[A-Z]{1,6}$), safe in a PostgREST in-list.
        if await supabase_admin.delete_rows("simmer_watchlist", {
                "source": "eq.rq", "symbol": f"in.({','.join(dropped_rq)})"}):
            deleted = len(dropped_rq)
    for r in rows:
        if r.get("source") == "rq" or str(r.get("symbol")).upper() in board_symbols:
            continue
        ov = r.get("overrides") or {}
        if isinstance(ov, dict) and ov.get("overnight"):
            cleaned = {k: v for k, v in ov.items() if k != "overnight"}
            await supabase_admin.upsert_row("simmer_watchlist", {
                "user_id": r["user_id"], "symbol": r["symbol"], "overrides": cleaned,
            }, on_conflict="user_id,symbol")
            stripped += 1
    if deleted or stripped:
        log.info("[overnight] prune dropped movers: %d rq rows deleted, %d overlays stripped",
                 deleted, stripped)
    return {"pruned_rq": deleted, "pruned_overlays": stripped}


async def reset_rq_end_of_day() -> dict:
    """End-of-day RQ reset (product decision): DELETE purely-RQ watchlist rows
    (source='rq') and STRIP the overnight overlay from user-owned rows, so RQ
    status clears and tomorrow re-imports whatever RelativeQs surfaces.

    The ANALYSIS is explicitly NOT touched: simmer_overnight (frozen baseline +
    premium verdict) and simmer_overnight_analysis (llm/combiner/outcome) are
    separate history tables that persist for later reference/plots. Best-effort;
    returns a small summary. Idempotent: a second run finds no rq rows/overlays."""
    rows = await supabase_admin.select_many(
        "simmer_watchlist", "id,user_id,symbol,source,overrides", {}) or []
    deleted = stripped = 0
    if any(r.get("source") == "rq" for r in rows):
        if await supabase_admin.delete_rows("simmer_watchlist", {"source": "eq.rq"}):
            deleted = sum(1 for r in rows if r.get("source") == "rq")
    for r in rows:
        if r.get("source") == "rq":
            continue                           # already deleted above
        ov = r.get("overrides") or {}
        if isinstance(ov, dict) and ov.get("overnight"):
            cleaned = {k: v for k, v in ov.items() if k != "overnight"}
            await supabase_admin.upsert_row("simmer_watchlist", {
                "user_id": r["user_id"], "symbol": r["symbol"], "overrides": cleaned,
            }, on_conflict="user_id,symbol")
            stripped += 1
    log.info("[overnight] RQ EOD reset: %d rq rows deleted, %d overlays stripped "
             "(analysis preserved)", deleted, stripped)
    return {"deleted": deleted, "stripped": stripped}


def _news_bad(mover_dir: str, sentiment: Optional[dict]) -> Optional[bool]:
    """Fold the already-graded news sentiment into a decisive-bad hint, if present."""
    if not sentiment:
        return None
    score = sentiment.get("score")
    if score is None:
        return None
    try:
        return float(score) < -0.1
    except (TypeError, ValueError):
        return None


async def refresh_analysis(provider, *, sentiment_by_symbol: Optional[dict] = None,
                           capture_pending: bool = True) -> int:
    """Each post-open sweep: re-read the same strikes for today's overnight rows
    and recompute the one verdict. Returns the number of rows updated.

    `capture_pending` gates the pending→captured upgrade (below). The caller passes
    True only inside a short post-open window (~09:35–10:30 ET): an "overnight"
    baseline taken at, say, 14:00 would measure premium drift / the verdict / the
    paid LLM read from the wrong starting point (the gap already happened), so past
    that window a name with no pre-open quotes is LEFT pending rather than captured
    against a mid-session baseline."""
    session = session_date()
    rows = await supabase_admin.list_simmer_overnight(session)
    if not rows:
        return 0
    updated = 0
    for row in rows:
        if not row.get("baseline") or not row.get("strikes"):
            # PENDING row: its baseline couldn't be captured pre-open (empty weekly
            # chain). The roster is frozen at the open, so we DON'T re-import or prune
            # here — we just capture the baseline now that quotes are live, upgrading the
            # name in place so it becomes tradable. Bounded to the early-open window
            # (capture_pending): outside it, leave it pending (a mid-day baseline would
            # misrepresent an overnight play). One-time per name; still no quotes → skip.
            if not capture_pending:
                continue
            snap = await capture_baseline(provider, row["symbol"], row["expiration"], row["dir"])
            if snap:
                verdict = pt.analyze(
                    direction=row["dir"], crowd=row.get("crowd"),
                    gap=float(row.get("gap") or 0.0), baseline=snap["baseline"],
                    latest=None, spot_baseline=snap["spot_baseline"])
                await supabase_admin.upsert_simmer_overnight({
                    "symbol": row["symbol"], "expiration": row["expiration"],
                    "session_date": session, "dir": row["dir"],
                    "gap": float(row.get("gap") or 0.0), "crowd": row.get("crowd"),
                    "strikes": snap["strikes"], "side": snap["side"],
                    "baseline": snap["baseline"], "spot_baseline": snap["spot_baseline"],
                    "latest": {}, "verdict": verdict,
                    "opp": {"side": snap.get("opp_side"), "strikes": snap.get("opp_strikes") or [],
                            "baseline": snap.get("opp_baseline") or {}, "latest": {}},
                })
                updated += 1
            continue
        opp = row.get("opp") or {}
        live = await refresh_live(provider, row["symbol"], row["expiration"],
                                  row["strikes"], row.get("side") or pt.toward_move_side(row["dir"]),
                                  opp_strikes=opp.get("strikes"), opp_side=opp.get("side"))
        if not live:
            continue
        news_bad = _news_bad(row.get("dir"), (sentiment_by_symbol or {}).get(row["symbol"]))
        verdict = pt.analyze(
            direction=row["dir"], crowd=row.get("crowd"), gap=float(row.get("gap") or 0.0),
            baseline=row["baseline"], latest=live["latest"],
            spot_baseline=float(row.get("spot_baseline") or 0.0),
            spot_now=live.get("spot_now"), news_bad=news_bad,
            opp_baseline=opp.get("baseline"), opp_latest=live.get("opp_latest"))
        # NOTE: this is an INSERT-on-conflict (PostgREST upsert), so the payload
        # must satisfy the table's NOT NULL columns (dir, gap) even though the row
        # already exists — carry them from the row being refreshed. On conflict,
        # only the provided columns update; baseline/strikes/thesis are preserved.
        # The immutable opp baseline/strikes/side are carried; only opp.latest moves.
        await supabase_admin.upsert_simmer_overnight({
            "symbol": row["symbol"], "expiration": row["expiration"], "session_date": session,
            "dir": row["dir"], "gap": float(row.get("gap") or 0.0),
            "latest": live["latest"], "volume": live["volume"], "verdict": verdict,
            "opp": {"side": opp.get("side"), "strikes": opp.get("strikes") or [],
                    "baseline": opp.get("baseline") or {}, "latest": live.get("opp_latest") or {}},
        })
        updated += 1
    return updated
