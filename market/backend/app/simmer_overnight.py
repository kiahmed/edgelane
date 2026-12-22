"""Overnight-movers orchestration (docs/simmer_path_b_spec.md §C).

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
  * `refresh_analysis(provider)` — fired each overnight tick after the open: re-read the
    same strikes live and recompute the one verdict per name.

The baseline (last-night close, captured once at 9:25) is NEVER recaptured once
set — table 1 is immutable; only `latest`/`verdict` move.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from . import simmer_config, simmer_premium_tracker as pt, simmer_relativeqs, supabase_admin
from . import simmer_overnight_combiner as combiner

log = logging.getLogger("edgelane.simmer.overnight")

_ET = ZoneInfo("America/New_York")
MIN_GAP = 0.02                       # ignore anything that moved < 2% overnight


def session_date() -> str:
    """Today's ET trading date (the key that scopes a day's overnight analysis)."""
    return datetime.now(_ET).date().isoformat()


async def log_call(row: dict) -> bool:
    """Keep one confirmed Path B call change (spec §9.1). Never read back by the engine."""
    return await supabase_admin.insert_row("simmer_overnight_calls", row)


def display_session(now: Optional[datetime] = None) -> str:
    """The session whose RQ roster is on the watchlist right now. The roster is cleared
    by the next weekday's 07:00 ET import, so overnight and over a weekend the cards keep
    showing the last session's final call rather than going blank."""
    now = now or datetime.now(_ET)
    day = now.date()
    if now.weekday() < 5 and now.hour >= 7:
        return day.isoformat()
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day.isoformat()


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


async def capture_baseline(provider, symbol: str, expiration: str, direction: str,
                           *, live: bool = False) -> dict:
    """Snapshot the strikes toward the move, their premiums and the underlying level.
    Returns {} on any data failure.

    live=False (pre-open): whatever quotes exist — last night's or pre-market. For the
    pre-open analysis only; nothing is decided or traded from it.
    live=True (from 09:31): only contracts quoted, and a stock traded, since today's open.
    This is the baseline the whole session is measured against."""
    try:
        chain = await (provider.live_chain if live else provider.chain)(symbol, expiration)
    except Exception as e:                   # noqa: BLE001
        log.warning("[overnight] baseline chain failed for %s: %s", symbol, e)
        return {}
    spot = None
    try:
        spot = (await (provider.live_quote if live else provider.quote)(symbol)).get("last")
    except Exception:                        # noqa: BLE001
        pass
    if not spot:
        return {}
    try:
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
            "live_baseline_at": datetime.now(_ET).isoformat() if live else None,
            "opp_side": opp_side,
            "opp_strikes": opp_strikes,
            "opp_baseline": pt.premium_map(chain, opp_strikes, opp_side) if opp_strikes else {},
        }
    except Exception:                        # noqa: BLE001 — one odd chain must not cost the others
        log.exception("[overnight] baseline capture failed for %s", symbol)
        return {}


async def refresh_live(provider, symbol: str, expiration: str,
                       strikes: list[float], side: str,
                       opp_strikes: list[float] | None = None,
                       opp_side: str | None = None) -> dict:
    """Re-read the SAME strikes (premium + volume) + the underlying, from quotes stamped
    since today's open only: a strike without one is left out, never filled in. Also
    maps the OPPOSITE-side strikes off the same chain (free) for the two-sided skew."""
    try:
        chain = await provider.live_chain(symbol, expiration)
    except Exception as e:                   # noqa: BLE001
        log.warning("[overnight] live chain failed for %s: %s", symbol, e)
        return {}
    spot_now = None
    try:
        spot_now = (await provider.live_quote(symbol)).get("last")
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
      * `created`  — a NEW row (PENDING or captured) was first written THIS pass, so
        there is nothing to refresh. It does NOT decide who is on the roster: the row
        outlives a prune, so a name that returns to the board is not "created" again.

    The roster must follow RelativeQs, NOT the option feed: pre-open the front-weekly
    chain often has no quotes yet, so the premium baseline can't be captured. We do
    NOT drop the name for that — a PENDING row (dir/gap/crowd/thesis, empty baseline)
    is planted so the name lands on the list now, and the baseline is captured on a
    later pass once bid/ask go live. This pre-open baseline is analysis only: from 09:31
    `refresh_analysis` replaces it, once, with the first live batch."""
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
    return True, existing is None


async def _upsert_watchlist_rq(user_id: str, mover: dict, expiration: str) -> bool:
    """Attach the overnight overlay to the user's watchlist for this name.

    NON-DESTRUCTIVE on a row the user already owns: if the name is already on
    their list, ONLY merge `overrides.overnight` — never touch their chosen
    expiration, their active flag, or flip source 'user'→'rq' (that would lose
    their pinned expiry, re-activate a name they switched off, and make a later
    'remove rq rows' cleanup delete their own row). A brand-new name is inserted
    as source='rq', pinned to the next expiry. A FAILED read writes nothing: it must
    never pass for "no row", or the insert would overwrite the user's own. Returns
    whether the overlay was written."""
    sym = mover["symbol"]
    rows = await supabase_admin.select_many(
        "simmer_watchlist", "overrides", {"user_id": f"eq.{user_id}", "symbol": f"eq.{sym}"})
    if rows is None:
        log.warning("[overnight] watchlist read failed for %s — RQ tag not written", sym)
        return False
    overnight = {
        "gap": float(mover["gap"]), "dir": mover["dir"], "crowd": mover.get("crowd"),
        "imported_at": datetime.now(timezone.utc).isoformat(),
    }
    if rows:
        overrides = dict(rows[0].get("overrides") or {})
        overrides["overnight"] = overnight
        # Only `overrides` in the payload → on-conflict updates ONLY that column;
        # expiration / active / source are left exactly as the user had them, so when the
        # overlay is stripped the row is back in its previous state. (The overnight card
        # takes its expiry from the analysis row, so an unpinned row needs no pin.)
        return await supabase_admin.upsert_row("simmer_watchlist", {
            "user_id": user_id, "symbol": sym, "overrides": overrides,
        }, on_conflict="user_id,symbol")
    return await supabase_admin.upsert_row("simmer_watchlist", {
        "user_id": user_id, "symbol": sym, "expiration": expiration,
        "active": True, "source": "rq", "overrides": {"overnight": overnight},
    }, on_conflict="user_id,symbol")


# From here on a name the overnight engine still can't read goes back to the regular sweep.
# Pending baselines are captured from 09:35 on 1-minute ticks, so 09:45 is several tries.
_OWNERSHIP_GRACE_UNTIL = (9, 45)


def can_serve(row: dict, now: datetime, open_: bool) -> bool:
    """Can the overnight engine actually judge this roster name right now? Before the
    grace time: yes, it is about to. After it: only with a running decision that is being
    kept fresh while the market is open (after the close the last one stands)."""
    if (str(row.get("session_date"))[:10] == now.date().isoformat()
            and (now.hour, now.minute) < _OWNERSHIP_GRACE_UNTIL):
        return True
    live = (row.get("verdict") or {}).get("live") or {}
    if not row.get("baseline") or not live.get("call"):
        return False
    max_gap = float(simmer_config.overnight_drift().get("max_gap_sec", 900))
    return not open_ or combiner.seconds_since(live.get("read_at"), now) <= max_gap


async def owner_check(rows: list[dict]) -> Callable[[dict], bool]:
    """A test for these watchlist rows: does the overnight engine own this one now? Owned =
    tagged RQ AND servable. Exactly one engine owns a row at any time, so an RQ name the
    overnight engine cannot read (no baseline, dead feed) falls back to the regular sweep
    instead of being watched by nobody. If the roster can't be read, the tag alone decides
    for this pass: better one tick unwatched than two engines contradicting each other."""
    if not any(supabase_admin.has_rq_overlay(r) for r in rows):
        return lambda r: False                 # nothing tagged → no roster read needed
    from .poller import _is_market_open
    now = datetime.now(_ET)
    roster = await supabase_admin.list_simmer_overnight(display_session(now))
    if roster is None:
        return supabase_admin.has_rq_overlay
    open_, _ = _is_market_open(str(_ET))
    served = {str(r.get("symbol") or "").upper() for r in roster if can_serve(r, now, open_)}
    return lambda r: (supabase_admin.has_rq_overlay(r)
                      and str(r.get("symbol") or "").strip().upper() in served)


def _rq_on(prefs: dict) -> bool:
    return bool(prefs.get("import_rq_overnight")) or prefs.get("overnight_analyze_all") is not False


async def sync_user_overlay(user_id: str) -> None:
    """The user just changed an RQ toggle: make it true for today, not from tomorrow's
    import. Off → their own rows lose the tag and return to the regular sweep. On → names
    they already hold that are on today's roster get it. Rows RQ itself added are left for
    the morning reset (they have no earlier state to return to), and nothing is added."""
    prefs = await supabase_admin.select_many(
        "simmer_settings", "import_rq_overnight,overnight_analyze_all",
        {"user_id": f"eq.{user_id}"})
    rows = await supabase_admin.select_many(
        "simmer_watchlist", "symbol,source,overrides", {"user_id": f"eq.{user_id}"})
    if prefs is None or rows is None:
        return
    on = _rq_on(prefs[0] if prefs else {})
    for r in rows:
        tagged = supabase_admin.has_rq_overlay(r)
        if on and not tagged:
            await attach_if_on_roster(user_id, r["symbol"])
        elif not on and tagged and r.get("source") != "rq":
            await supabase_admin.upsert_row("simmer_watchlist", {
                "user_id": user_id, "symbol": r["symbol"],
                "overrides": {k: v for k, v in r["overrides"].items() if k != "overnight"},
            }, on_conflict="user_id,symbol")


async def attach_if_on_roster(user_id: str, symbol: str) -> bool:
    """A user just added `symbol`. If it is on today's frozen RQ roster and they have RQ
    on, attach the overlay now — RQ owns the name for the day even when it is added
    after the import. Adds nothing to the roster itself."""
    row = await supabase_admin.get_simmer_overnight_by_symbol(symbol, session_date())
    if not row:
        return False
    srows = await supabase_admin.select_many(
        "simmer_settings", "import_rq_overnight,overnight_analyze_all",
        {"user_id": f"eq.{user_id}"})
    if srows is None:
        return False                           # can't read the opt-out → don't override it
    if not _rq_on(srows[0] if srows else {}):
        return False
    gap = float(row.get("gap") or 0.0)
    await _upsert_watchlist_rq(user_id, {
        "symbol": str(symbol).upper(), "gap": gap,
        "dir": row.get("dir") or ("up" if gap > 0 else "down"), "crowd": row.get("crowd"),
    }, row.get("expiration"))
    return True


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
    import_users = await supabase_admin.users_with_overnight_import()
    # Toggle 2 (default ON): for these users, analyze ONLY movers they ALREADY
    # watch — the intersection of their watchlist and today's RQ board. Never
    # imports a new name; only attaches the overnight overlay to an existing row.
    holders = await supabase_admin.users_with_overnight_analyze_all()
    # Who already has which of these names, and is it tagged RQ? Any of these reads
    # failing raises: the loop logs it and asks again, instead of half-updating the list.
    watch = await supabase_admin.select_many(
        "simmer_watchlist", "user_id,symbol,overrides",
        {"symbol": f"in.({','.join(sorted(m['symbol'] for m in movers))})"})
    if import_users is None or holders is None or watch is None:
        raise RuntimeError("user/watchlist read failed — RQ import skipped, retrying")
    analyze_users = [u for u in holders if u not in set(import_users)]
    tagged = {(r["user_id"], str(r["symbol"]).upper()): supabase_admin.has_rq_overlay(r)
              for r in watch}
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
        # The roster IS the latest board, on every pass. RQ sends only its top 8, so names
        # drop out and come back all morning; whoever lacks the tag gets it (back). What a
        # user did to their own watchlist has no say here: this is the system-wide RQ list.
        for uid in import_users:                       # toggle 1 — import the name
            if not tagged.get((uid, m["symbol"])):
                imported += bool(await _upsert_watchlist_rq(uid, m, exp))
        for uid in analyze_users:                      # toggle 2 — only names they hold
            if tagged.get((uid, m["symbol"])) is False:
                # Non-destructive: only merges overrides.overnight on the existing row.
                analyzed += bool(await _upsert_watchlist_rq(uid, m, exp))
        if not created:
            # Refresh the moving fields (gap/dir/crowd, with dir-flip side-safety for a
            # captured row; a plain field update for a still-pending one). The pending→
            # captured upgrade itself is handled in _ensure_overnight_row.
            await _refresh_overnight_mover(provider, m, exp, session, summarize=summarize)
    # Roster follows RelativeQs: a name that has FALLEN OFF today's board is pruned so
    # the list tracks RQ between pulls. Prune against the RAW board (every symbol RQ
    # still surfaces), NOT the ≥2% eligible subset — else a name whose pre-open gap
    # merely dips under 2% on one pass would flicker off the list. Safe because the `if not movers`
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
            "latest": {}, "verdict": verdict, "live_baseline_at": None,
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
        "simmer_watchlist", "user_id,symbol,source,overrides", {})
    if rows is None:
        raise RuntimeError("watchlist read failed — names RQ dropped were not removed, retrying")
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


async def resync_rq_roster() -> dict:
    """One-shot RECOVERY: rebuild today's RQ watchlist rows from the PRESERVED
    `simmer_overnight` snapshot. Use when the roster was wrongly trimmed (e.g. the old
    post-open prune that followed RQ's live API past the open) — the analysis rows are
    kept as history, so every name still in today's snapshot can be re-materialised onto
    the watchlist WITHOUT re-fetching RelativeQs (it respects the freeze: only today's
    snapshot, nothing new). For import users the source='rq' row is re-created; for
    analyze users the overlay is re-attached only onto a row they still have. Each row's
    OWN stored expiration is reused (no provider needed). Non-destructive — reuses
    `_upsert_watchlist_rq`.

    Deliberately a MANUAL one-shot, never a loop step: the snapshot holds every name RQ
    listed at any point today, so this also brings back names that had left RQ's final
    pre-open list, and names a user removed after the open."""
    session = session_date()
    rows = await supabase_admin.list_simmer_overnight(session) or []
    if not rows:
        return {"snapshot": 0, "import_rows": 0, "analyze_overlays": 0}
    import_users = await supabase_admin.users_with_overnight_import() or []
    analyze_users = [u for u in (await supabase_admin.users_with_overnight_analyze_all() or [])
                     if u not in set(import_users)]
    import_rows = analyze_overlays = 0
    for row in rows:
        sym = str(row.get("symbol") or "").upper()
        exp = row.get("expiration")
        if not sym or not exp:
            continue
        gap = float(row.get("gap") or 0.0)
        mover = {"symbol": sym, "gap": gap,
                 "dir": row.get("dir") or ("up" if gap > 0 else "down"),
                 "crowd": row.get("crowd")}
        for uid in import_users:                        # re-create the rq row (or merge)
            await _upsert_watchlist_rq(uid, mover, exp)
            import_rows += 1
        for uid in analyze_users:                       # re-attach overlay only if they kept the name
            if await supabase_admin.get_watchlist_row(uid, sym):
                await _upsert_watchlist_rq(uid, mover, exp)
                analyze_overlays += 1
    log.info("[overnight] RQ roster resync: %d snapshot rows → %d import rows, %d analyze overlays",
             len(rows), import_rows, analyze_overlays)
    return {"snapshot": len(rows), "import_rows": import_rows, "analyze_overlays": analyze_overlays}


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
                           capture_live: bool = True) -> int:
    """Each post-open sweep: re-read the same strikes for today's overnight rows
    and recompute the one verdict. Returns the number of rows updated.

    The session is judged from LIVE quotes only. The baseline taken before the open holds
    last night's / pre-market option quotes, so the first pass after 09:31 replaces it with
    a fresh live batch (`live_baseline_at`) and the full analysis runs from there. Until a
    name has that baseline nothing is decided for it. `capture_live` is True only in the
    opening window (09:31–10:30): a baseline taken at 14:00 would measure the gap play from
    the wrong starting point, so a name with no live quotes by then sits the day out."""
    session = session_date()
    rows = await supabase_admin.list_simmer_overnight(session)
    if not rows:
        return 0
    scored_by = {str(a.get("symbol") or "").upper(): (a.get("combiner") or {}).get("final")
                 for a in await supabase_admin.list_simmer_overnight_analysis(session) or []}
    memory_cfg = {**simmer_config.overnight_drift(),
                  "enter_confirm_sec": simmer_config.overnight_alert().get("flip_confirm_sec", 540)}
    updated = 0
    for row in rows:
        if not row.get("live_baseline_at"):
            if not capture_live:
                continue
            snap = await capture_baseline(provider, row["symbol"], row["expiration"], row["dir"],
                                          live=True)
            if not snap:
                continue                       # not quoting live yet: next tick
            fresh = {
                "strikes": snap["strikes"], "side": snap["side"], "baseline": snap["baseline"],
                "spot_baseline": snap["spot_baseline"], "live_baseline_at": snap["live_baseline_at"],
                "opp": {"side": snap.get("opp_side"), "strikes": snap.get("opp_strikes") or [],
                        "baseline": snap.get("opp_baseline") or {}, "latest": {}}}
            if not await supabase_admin.upsert_simmer_overnight({
                    "symbol": row["symbol"], "expiration": row["expiration"], "session_date": session,
                    "dir": row["dir"], "gap": float(row.get("gap") or 0.0), "crowd": row.get("crowd"),
                    "latest": {}, **fresh}):
                continue                       # not saved: a decision must not rest on it
            row = {**row, **fresh}             # and analyse it now, from this same batch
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
        # Build on the last decision instead of starting over: `live` is the running,
        # confirmed call the card and the alerts read. Advanced only on a fresh read, so
        # a data gap can never confirm a change. Grading columns are not touched.
        memory = (row.get("verdict") or {}).get("live")
        if live["latest"] and live.get("spot_now"):
            memory = combiner.advance(
                memory, {**verdict, "dir": row["dir"], "gap": float(row.get("gap") or 0.0),
                         "spot_baseline": row.get("spot_baseline")},
                scored_by.get(str(row["symbol"]).upper()), now=datetime.now(_ET), cfg=memory_cfg)
        if memory:
            verdict["live"] = memory
            was = ((row.get("verdict") or {}).get("live") or {}).get("call")
            if memory.get("call") != was:
                # Every confirmed call change is kept (spec §9.1) — a record, never read
                # back by the engine, so a failed write costs nothing but the row.
                await log_call({
                    "session_date": session, "symbol": row["symbol"],
                    "at": memory.get("at") or datetime.now(_ET).isoformat(),
                    "call": memory.get("call"), "prev_call": was,
                    "confidence": memory.get("confidence"), "source": memory.get("source"),
                    "grade": memory.get("grade")})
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
