"""Simmer — premium-selling readiness engine, HTTP surface (docs/simmer_path_a_spec.md).

Every endpoint sits behind the `ensure_tool(user, "simmer")` gate, follows the
repo's no-prefix convention (full path in each decorator) and returns plain
dicts.

Data plane (architecture decision 2026-08-16, superseding the Matrix
client-RLS pattern): **this API is the browser's ONLY surface** — every data
read and write goes through here with the verified JWT, and identity itself
flows through /auth/* (see routes/auth_proxy.py). Watchlist writes are
service-role upserts scoped to the caller's verified user id; the RLS policies
on the Supabase tables remain purely as defense-in-depth that no client uses.
Alerts stay backend-written only (watcher fan-out).

`/simmer/analyze/{symbol}` calls `simmer_watcher.analyze_symbol` — the SAME
function the sweep runs — always with persist=False, so the on-demand and
scheduled paths can never diverge and an on-demand call never pollutes
calibration. Engine-verdict rows come ONLY from the sweep. When the market is
closed the route serves the last stored (frozen) verdict instead of recomputing;
if nothing is stored it returns a provisional, unpersisted compute so the card
doesn't hang (the sweep owns both the expiry roll and its one-time persist).

Settings enforcement is server-side and authoritative: bounded knobs are
clamped through `simmer_config.clamp_setting` (short-delta band hard-clamped
to 0.15–0.40), and `gate_overrides` is validated against the TOGGLEABLE
allow-list — a client asking to disable a locked gate gets a 422, not a
silent ignore.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ..auth import get_current_user, require_admin
from ..config import get_settings
from ..earnings_engine import build_earnings_analyzer
from ..entitlements import ensure_tool
from .. import alert_mail
from .. import simmer_config
from .. import simmer_news
from .. import simmer_overnight as overnight
from .. import simmer_quotes
from .. import simmer_overnight_combiner as combiner
from .. import simmer_market_direction as direction
from .. import simmer_paper
from .. import simmer_watcher
from .. import supabase_admin
from ..simmer_engine import STRUCTURES
from ..simmer_watcher import state as simmer_state

log = logging.getLogger("edgelane.market.simmer")
router = APIRouter()


async def require_simmer_access(request: Request,
                                user: dict = Depends(get_current_user)) -> dict:
    await ensure_tool(user, "simmer")
    return user


_GATE = [Depends(require_simmer_access)]


async def require_simmer_setup() -> None:
    """Fail CLOSED on the on-demand scoring/validating routes until the DB-held
    setup has loaded. Without this they'd run on the code defaults (dte_min 7,
    empty blocked_tickers so SPX/NDX pass, empty universe) — the exact wrong
    verdicts the watcher's own setup_loaded() guard exists to prevent. 503 so the
    client retries rather than acting on a bad answer."""
    if not simmer_config.setup_loaded():
        raise HTTPException(503, "simmer configuration not loaded yet — try again shortly")


_SETUP_GATE = [Depends(require_simmer_setup)]


def _tradier(request: Request):
    c = getattr(request.app.state, "tradier", None)
    if c is None:
        raise HTTPException(500, "tradier client not initialized")
    return c


def _db(request: Request):
    return getattr(request.app.state, "db", None)


def _dte(exp_iso: str) -> int:
    try:
        return (date.fromisoformat(str(exp_iso)[:10]) - date.today()).days
    except (TypeError, ValueError):
        return 0


# ── Read-only integration API (soljet-postiz upstream contract) ─────────────
# A SEPARATE surface from the browser API above: bearer-token auth via
# SIMMER_API_TOKEN (Secret Manager `simmer-api-token`), no user JWT. Read-only —
# it exposes the sweep's already-computed verdicts to the posting pipeline and
# never writes. Blank token ⇒ 401 (dark until provisioned).
_SIMMER_SYM_RE = re.compile(r"^[A-Z.\-]{1,10}$")
_SIMMER_STATE_BLOCKS = ("card", "score", "gates", "sentiment", "evolution", "overnight")


async def _overnight_block(sym: str) -> dict:
    """The "Overnight" card tab's data (docs/simmer_path_b_spec.md §C).
    `active` False → the tab stays dark (no overnight analysis for this name).

    Keyed to (symbol, today's session) only — NOT the readiness card's current
    expiration. The import captures one overnight row per name per day on the
    expiry it chose at 09:25; the sweep may later settle the card on a different
    expiry (near-dated 0DTE for mega-caps, chain gaps, etc.). Matching on
    expiration left the tab dark for exactly those names despite a live row, so
    the tab now follows the name, not the expiry."""
    session = overnight.display_session()
    row = await supabase_admin.get_simmer_overnight_by_symbol(sym, session)
    if not row:
        return {"active": False}
    if not row.get("baseline"):
        # PENDING: imported from RelativeQs but the premium baseline hasn't been
        # captured yet (pre-open the front-weekly chain has no quotes). Surface the
        # name + why-it-moved; the verdict fills in once the baseline lands at the open.
        return {
            "active": True, "pending": True, "expiration": row.get("expiration"),
            "thesis": row.get("thesis"),
            "dir": row.get("dir"), "gap": float(row.get("gap") or 0.0),
            "crowd": row.get("crowd"), "as_of": row.get("updated_at"),
        }
    an = await supabase_admin.get_simmer_overnight_analysis(sym, session)
    llm = (an or {}).get("llm") or {}
    comb = (an or {}).get("combiner") or {}
    # Phase B: if the LLM was re-called on an intraday reversal, its updated read
    # supersedes the stale 09:25 one for the catalyst REASONING (premium stays master).
    recall = (an or {}).get("llm_recall") or {}
    if recall.get("call"):
        llm = {**llm, "why_moved": recall.get("why_moved") or llm.get("why_moved"),
               "one_liner": recall.get("one_liner") or llm.get("one_liner"),
               "deserved": recall.get("deserved"), "web_social_sentiment": recall.get("sentiment"),
               "sustain": recall.get("sustain") or llm.get("sustain")}

    # ONE user-facing verdict. The premium/price read, the catalyst read, and the
    # intraday drift override are folded IN SEQUENCE into a single call + ordered
    # steps (never separate, competing opinions). The bake-off candidates stay in
    # simmer_overnight_analysis for grading; the card shows only this.
    premium = dict(row.get("verdict") or {})
    premium.update(dir=row.get("dir"), gap=float(row.get("gap") or 0.0), crowd=row.get("crowd"))
    decision = combiner.reconcile(premium, llm, comb, drift_cfg=simmer_config.overnight_drift())

    out = {
        "active": True,
        "expiration": row.get("expiration"),
        "thesis": row.get("thesis"),
        "verdict": {"call": decision["call"], "confidence": decision["confidence"],
                    "steps": decision["steps"], "source": decision["source"],
                    "grade": ((row.get("verdict") or {}).get("live") or {}).get("grade")},
        "dir": row.get("dir"),
        "gap": float(row.get("gap") or 0.0),
        "crowd": row.get("crowd"),
        "side": row.get("side"),
        "strikes": row.get("strikes") or [],
        "baseline": row.get("baseline") or {},
        "latest": row.get("latest") or {},
        "spot_baseline": row.get("spot_baseline"),
        "as_of": row.get("updated_at"),
    }
    # Catalyst REASONING (why it moved / sustain / chips) — supporting detail under the
    # one verdict, NOT its own call. No llm_only/combiner toggle (they resolved to the
    # same call and read as a second opinion).
    if an and llm.get("call"):
        out["catalyst"] = {
            "why_moved": llm.get("why_moved"),
            "one_liner": llm.get("one_liner"),
            "catalyst_type": llm.get("catalyst_type"),
            "deserved": llm.get("deserved"),
            "sentiment": llm.get("web_social_sentiment"),
            "sustain": llm.get("sustain"),
            "provider": llm.get("provider"),
            "outcome": an.get("outcome"),
            # True when the read was refreshed by a Phase B reversal recall.
            "recalled": bool(recall.get("call")),
        }
    return out


def require_simmer_api_token(authorization: str | None = Header(default=None)) -> None:
    """Bearer-token gate for the integration API. 401 when the server token is
    unset (feature closed) or the presented token is missing / mismatched.
    Constant-time compare so a mismatch can't be timed."""
    token = (get_settings().simmer_api_token or "").strip()
    if not token:
        raise HTTPException(401, "simmer integration API not configured")
    presented = ""
    if authorization and authorization[:7].lower() == "bearer ":
        presented = authorization[7:].strip()
    if not presented or not hmac.compare_digest(presented, token):
        raise HTTPException(401, "invalid or missing bearer token")


_API_TOKEN_GATE = [Depends(require_simmer_api_token)]


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _ready_summary(env: dict) -> dict:
    return {
        "symbol": str(env.get("symbol") or "").upper(),
        "expiration": env.get("expiration"),
        "score": env.get("score"),
        "structure": env.get("structure"),
        "decision": env.get("decision"),
        "computed_at": env.get("computed_at"),
    }


def _state_block(env: dict, block: str, db) -> dict:
    """Slice one block out of the latest envelope. Read-only projections; never
    recomputes."""
    if block == "card":
        return {
            "symbol": str(env.get("symbol") or "").upper(),
            "expiration": env.get("expiration"),
            "decision": env.get("decision"),
            "score": env.get("score"),
            "structure": env.get("structure"),
            "strikes": env.get("strikes"),
            "credit_fill": env.get("credit_fill"),
            "max_loss": env.get("max_loss"),
            "pop_breakeven": env.get("pop_breakeven"),
            "spot": env.get("spot"),
            "regime": (env.get("regime") or {}).get("state"),
            "computed_at": env.get("computed_at"),
        }
    if block == "score":
        return {"score": env.get("score"), "decision": env.get("decision"),
                "components": env.get("components") or {}}
    if block == "gates":
        return {"vetoed": bool(env.get("veto_reasons")),
                "veto_reasons": env.get("veto_reasons") or [],
                "avoid_if": env.get("avoid_if") or []}
    if block == "sentiment":
        comps = env.get("components") or {}
        return {"sentiment_lean": comps.get("sentiment_lean") or {}}
    if block == "evolution":
        sym = str(env.get("symbol") or "").upper()
        hist: list = []
        if db is not None:
            try:
                hist = db.simmer_readiness_history(sym) or []
            except Exception:
                hist = []
        if not hist:      # fall back to the single current point
            hist = [{"ts": env.get("computed_at"), "score": env.get("score"),
                     "decision": env.get("decision")}]
        return {"history": hist}
    return {}


@router.get("/simmer/ready", dependencies=_API_TOKEN_GATE)
async def simmer_ready(since: str | None = Query(default=None)):
    """Names currently `ready`, optionally only those computed after `since`
    (ISO-8601). Reads the in-memory readiness cache the sweep maintains."""
    since_dt = _parse_iso(since)
    out: list[dict] = []
    for env in simmer_state.latest_by_key.values():
        if str(env.get("decision")) != "ready":
            continue
        if simmer_watcher._expired(env.get("expiration")):
            continue                 # an expired contract is never ready (a closed-market card may still show it)
        if since_dt is not None:
            computed = _parse_iso(env.get("computed_at"))
            if computed is not None and computed <= since_dt:
                continue
        out.append(_ready_summary(env))
    out.sort(key=lambda r: (r["symbol"], str(r.get("expiration") or "")))
    return {"ready": out, "count": len(out), "since": since}


@router.get("/simmer/state/{symbol}", dependencies=_API_TOKEN_GATE)
async def simmer_state_block(symbol: str, request: Request,
                             block: str = Query(default="card")):
    """One block of a symbol's latest envelope (card|score|gates|sentiment|
    evolution)."""
    sym = (symbol or "").upper()
    if not _SIMMER_SYM_RE.match(sym):
        raise HTTPException(422, f"invalid symbol {symbol!r}")
    if block not in _SIMMER_STATE_BLOCKS:
        raise HTTPException(422, f"invalid block {block!r}; allowed: "
                            f"{', '.join(_SIMMER_STATE_BLOCKS)}")
    if block == "overnight":       # RQ names have no readiness envelope while RQ owns them
        return {"symbol": sym, "block": block,
                "data": await _overnight_block(sym)}
    env = _readiness_for(sym, None)
    if env is None:
        raise HTTPException(404, f"no readiness for {sym}")
    return {"symbol": sym, "block": block, "data": _state_block(env, block, _db(request))}


@router.get("/simmer/overnight/{symbol}", dependencies=_GATE)
async def simmer_overnight_block(symbol: str):
    """The Overnight card tab's data for a signed-in user (docs/simmer_path_b_spec.md §C →
    "Overnight movers"). User-JWT gated (unlike /simmer/state, which is for the
    token-bearing snap/postiz readers). `active` false → the tab stays dark."""
    sym = (symbol or "").upper()
    if not _SIMMER_SYM_RE.match(sym):
        raise HTTPException(422, f"invalid symbol {symbol!r}")
    return {"symbol": sym, "data": await _overnight_block(sym)}


@router.post("/simmer/overnight/resync", dependencies=[Depends(require_admin)])
async def simmer_overnight_resync():
    """Admin one-shot RECOVERY: rebuild today's RQ watchlist rows from the preserved
    `simmer_overnight` snapshot — for use after the roster was wrongly trimmed (the old
    post-open prune). Re-fetches nothing from RelativeQs (respects the freeze: only
    today's snapshot). Gated by the ADMIN path (admin token / admin user), NOT the
    read-only integration token — this WRITES to every import user's watchlist. A manual
    action only — it can re-add a name a user deleted today, so it is never on a loop."""
    res = await overnight.resync_rq_roster()
    return {"ok": True, **res}


@router.get("/simmer/snap/{symbol}", dependencies=_API_TOKEN_GATE,
            response_class=HTMLResponse)
async def simmer_snap(symbol: str):
    """Server-rendered card as standalone HTML for the snapshot service to
    screenshot — the SPA is behind user login and a headless browser has no
    session, so `simmer-snap` sets `Authorization: Bearer <SIMMER_API_TOKEN>`
    and hits THIS instead. Read-only; renders the cached envelope, no user JWT."""
    from .. import simmer_snap as snap
    sym = (symbol or "").upper()
    if not _SIMMER_SYM_RE.match(sym):
        raise HTTPException(422, f"invalid symbol {symbol!r}")
    env = _readiness_for(sym, None)
    if env is None:
        raise HTTPException(404, f"no readiness for {sym}")
    bands = simmer_config.decision_bands()
    return HTMLResponse(snap.render_snap_card(
        env, ready=float(bands.get("ready", 70.0)), watch=float(bands.get("watch", 50.0))))


# ── Config / status ─────────────────────────────────────────────────────────
@router.get("/simmer/version")
async def simmer_version_endpoint():
    """The app version for the UI footer. Public (no auth) so the footer shows it on
    every page; DB-held single source of truth (front + back read the same value)."""
    return {"version": simmer_config.app_version()}


@router.get("/simmer/config", dependencies=_GATE)
async def simmer_config_endpoint():
    """Public knob defaults + engine version (nothing here is a secret)."""
    return {
        "engine_version": simmer_config.engine_version(),
        "decision": simmer_config.decision_bands(),
        "weights": simmer_config.weights(),
        "gates": simmer_config.gates(),
        "targets": simmer_config.targets(),
        "management": simmer_config.management(),
        "cadence": simmer_config.cadence(),
        "tickers": simmer_config.tickers(),
        "blocked_tickers": sorted(simmer_config.blocked_tickers()),
        "structures": list(STRUCTURES),
        "social": simmer_config.social(),
        "locked_gates": list(simmer_config.LOCKED_GATES),
        "toggleable_gates": list(simmer_config.TOGGLEABLE_GATES),
        "user_clamps": {k: list(v) for k, v in simmer_config.user_clamps().items()},
        "alerts": {"hysteresis_margin": simmer_watcher.HYSTERESIS_MARGIN,
                   "ready_dwell_sec": simmer_watcher.READY_DWELL_SEC},
    }


@router.get("/simmer/status", dependencies=_GATE)
async def simmer_status():
    """Watcher-loop health — mirrors the shape of `/status`."""
    s = simmer_state
    return {
        "alive": True,
        "is_running": s.is_running,
        "market_open": s.market_open,
        "market_reason": s.market_reason,
        # is a watched pair being read now, and if not why (the row label of a ticker
        # with no reading yet): closed | opening | setup | paused | now
        "readiness_reads": simmer_watcher.read_state(),
        "opening_read": "%02d:%02d" % simmer_watcher.OPENING_READ,
        "last_sweep_at": s.last_sweep_at,
        "sweep_count": s.sweep_count,
        "watched_count": s.watched_count,
        "watchlist_source": s.watchlist_source,
        "keys_tracked": sorted(s.latest_by_key.keys()),
        "regime": s.regime,
        "dispersion": s.dispersion,
        "alerts_fired": s.alerts_fired,
        "alert_states": {k: v.get("state") for k, v in s.alert_states.items()},
        "last_error": s.last_error,
        "last_error_by_symbol": dict(s.last_error_by_symbol),
        "outcomes": {"last_run_at": s.last_outcome_run_at,
                     "recorded": s.outcomes_recorded},
        "iv_history_last_date": s.last_iv_history_date,
        "rq_board": overnight.board_view(),
        "quotes": simmer_quotes.current.health() if simmer_quotes.current else None,
        "engine_version": simmer_config.engine_version(),
    }


# ── Watchlist (reads here; writes are client-side under RLS) ────────────────
def _readiness_for(symbol: str, expiration: str | None) -> dict | None:
    """Latest readiness from the in-memory cache. `expiration` None (auto)
    matches any key of that symbol — newest computed_at wins."""
    sym = symbol.upper()
    if expiration:
        return simmer_state.latest_by_key.get(f"{sym}|{expiration}")
    best = None
    for key, env in simmer_state.latest_by_key.items():
        if key.startswith(f"{sym}|"):
            if best is None or str(env.get("computed_at")) > str(best.get("computed_at")):
                best = env
    return best


@router.get("/simmer/watchlist")
async def get_watchlist(request: Request,
                        user: dict = Depends(require_simmer_access)):
    rows = await supabase_admin.select_many(
        "simmer_watchlist",
        "id,symbol,expiration,position,active,overrides,created_at,updated_at",
        {"user_id": f"eq.{user['id']}", "active": "eq.true"},
        order="position.asc,symbol.asc")
    supabase_ok = rows is not None
    # Overnight confidence per symbol today — the SAME reconciled number the card
    # shows (reconcile() folds premium + catalyst + intraday drift). NOT combiner.final
    # (frozen): if the tape flipped a name to 'wait', the card shows ~30% while the
    # frozen combiner still reads ~82%, and the filter must match the card. ONE batch
    # read; best-effort; absent → the row just has no overnight_conf.
    ovn_conf: dict[str, Any] = {}
    ovn_call: dict[str, str] = {}
    # Names imported from RQ whose premium baseline hasn't been captured yet (pre-open
    # the front-weekly chain has no quotes) — PENDING rows with no verdict/confidence.
    # The min-conf filter must not hide these (they have nothing to judge), but a
    # POST-capture row whose analysis merely lacks a confidence must still be filtered —
    # so the frontend ties its bypass to THIS flag, not to a null confidence.
    pending_syms: set[str] = set()
    try:
        session = overnight.display_session()
        an_by = {str(a.get("symbol") or "").upper(): a
                 for a in await supabase_admin.list_simmer_overnight_analysis(session) or []}
        prem_by = {}
        for ro in (await supabase_admin.list_simmer_overnight(session) or []):
            sym_o = str(ro.get("symbol") or "").upper()
            if not ro.get("baseline"):
                pending_syms.add(sym_o)
            v = dict(ro.get("verdict") or {})
            v.update(dir=ro.get("dir"), gap=float(ro.get("gap") or 0.0), crowd=ro.get("crowd"))
            prem_by[sym_o] = v
        drift_cfg = simmer_config.overnight_drift()
        for sym in (set(prem_by) | set(an_by)) - pending_syms:
            a = an_by.get(sym) or {}
            decision = combiner.reconcile(prem_by.get(sym) or {}, a.get("llm") or {},
                                          a.get("combiner") or {}, drift_cfg=drift_cfg)
            ovn_call[sym] = decision["call"]
            if decision.get("confidence") is not None:
                ovn_conf[sym] = decision["confidence"]
    except Exception:
        log.exception("watchlist: overnight read failed")
        ovn_conf, ovn_call = {}, {}
    rq_owns = await overnight.owner_check(rows or [])
    out = []
    for r in rows or []:
        sym = str(r.get("symbol") or "").upper()
        if rq_owns(r):
            # One opinion on screen, the overnight one. The regular readiness card comes
            # back by itself when the overnight engine stops owning the row.
            out.append({**r, "rq_owned": True, "readiness": None, "overnight_conf": ovn_conf.get(sym),
                        "overnight_call": ovn_call.get(sym),
                        "overnight_pending": sym in pending_syms})
            continue
        exp = str(r.get("expiration"))[:10] if r.get("expiration") else None
        env = _readiness_for(sym, exp)
        if env is None and exp:
            db = _db(request)
            if db is not None:
                env = await asyncio.to_thread(db.latest_simmer_readiness, sym, exp)
        out.append({**r, "rq_owned": False, "readiness": env, "overnight_conf": None,
                    "overnight_call": None, "overnight_pending": False})
    return {"watchlist": out, "supabase": supabase_ok,
            "write_model": "api",   # ALL data writes via this API; Supabase in the browser is sign-in only
            "last_sweep_at": simmer_state.last_sweep_at}


async def _validate_symbol(request: Request, symbol: str,
                           expiration: str | None = None) -> dict:
    """Shared validation: the symbol must be Simmer-eligible AND carry a
    tradable options chain. Never writes anything."""
    sym = (symbol or "").strip().upper()
    if not sym or not re.fullmatch(r"[A-Z.\-]{1,10}", sym):
        raise HTTPException(422, f"invalid symbol {symbol!r}")
    rule = simmer_config.ticker_rule(sym)
    if not rule.get("eligible", True):
        raise HTTPException(422, f"{sym} is not eligible for Simmer "
                                 f"({rule.get('ineligible_reason', 'not tradable')})")
    tradier = _tradier(request)
    quote = await tradier.stock_quote(sym)
    spot = simmer_watcher._first_price(quote)
    if not spot:
        raise HTTPException(404, f"no quote for {sym}")
    exps = await tradier.option_expirations(sym)
    listed = sorted({str(e)[:10] for e in exps or [] if e})
    if not listed:
        raise HTTPException(422, f"{sym} has no listed options chain")
    if expiration and str(expiration)[:10] not in listed:
        raise HTTPException(422, f"expiration {expiration} is not listed for {sym}")
    return {"symbol": sym, "valid": True, "spot": spot,
            "expirations": listed[:20], "write_model": "client_rls"}


@router.get("/simmer/validate/{symbol}", dependencies=_GATE + _SETUP_GATE)
async def validate_symbol(symbol: str, request: Request,
                          expiration: str | None = Query(default=None)):
    return await _validate_symbol(request, symbol, expiration)


class WatchlistAdd(BaseModel):
    position: int | None = Field(default=None, ge=0, le=999)
    symbol: str
    expiration: str | None = None


def _nudge_listeners(request: Request) -> None:
    """The news listeners follow the watchlist. Tell them it changed, so a ticker
    added or removed here shows on the Listeners page within seconds, not at their
    next one-minute re-read. Best effort: never fails the request."""
    try:
        svc = getattr(request.app.state, "path_a_listen", None)
        if svc is not None:
            svc.nudge()
    except Exception:
        log.debug("listeners nudge failed", exc_info=True)


async def _first_reading(request: Request, symbol: str, expiration: str | None) -> None:
    """A ticker added or re-pinned in the session is read at once, not at the next sweep
    (owner, 2026-12-29). The request waits a few seconds for it so the list that comes
    back already shows the reading; a slow one finishes in the background. Never fails
    the request: the next sweep reads the pair in any case."""
    try:
        task = simmer_watcher.start_first_reading(_db(request), symbol, expiration)
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), simmer_watcher.FIRST_READING_WAIT_S)
    except asyncio.CancelledError:
        raise
    except Exception:              # timeout, provider gap, unlisted: logged by the task
        pass


@router.post("/simmer/watchlist", dependencies=_SETUP_GATE)
async def post_watchlist(body: WatchlistAdd, request: Request,
                         user: dict = Depends(require_simmer_access)):
    """Validate, then WRITE the row on behalf of the verified user
    (service-role upsert on (user_id, symbol)). API-first data plane — the
    browser never writes Supabase tables directly; Supabase in the client is
    for SIGN-IN only (it is the identity provider issuing the JWT)."""
    validated = await _validate_symbol(request, body.symbol, body.expiration)
    validated.pop("write_model", None)   # GET's field; stale "client_rls" here
    uid = str(user["id"])
    if uid in ("admin", "dev-local"):
        raise HTTPException(422, "watchlist rows belong to a signed-in user "
                                 "account; the admin/dev bypass has none")
    # A user add/re-add CLAIMS the row as source='user' — so if the name was an RQ
    # import, the EOD reset only strips its overlay instead of deleting the row the
    # user deliberately kept (reset deletes source='rq' only).
    row = {"user_id": uid, "symbol": validated["symbol"], "active": True, "source": "user"}
    if body.position is not None:
        row["position"] = int(body.position)
    if body.expiration:
        row["expiration"] = str(body.expiration)[:10]
    ok = await supabase_admin.upsert_row(
        "simmer_watchlist", row, on_conflict="user_id,symbol")
    if not ok:
        raise HTTPException(502, "watchlist write failed (Supabase unreachable "
                                 "or unconfigured)")
    try:
        # Added mid-day but already on today's RQ roster → RQ owns it right away.
        await overnight.attach_if_on_roster(uid, validated["symbol"])
    except Exception:
        log.exception("RQ overlay attach failed for %s", validated["symbol"])
    _nudge_listeners(request)
    await _first_reading(request, validated["symbol"], row.get("expiration"))
    return {**validated, "written": True}


@router.delete("/simmer/watchlist/{symbol}")
async def delete_watchlist(symbol: str, request: Request,
                           user: dict = Depends(require_simmer_access)):
    """Remove a symbol from the caller's watchlist (service-role, scoped to the
    verified user id — a user can only ever delete their own row)."""
    sym = (symbol or "").strip().upper()
    if not re.fullmatch(r"[A-Z.\-]{1,10}", sym):
        raise HTTPException(422, f"invalid symbol {symbol!r}")
    ok = await supabase_admin.delete_rows(
        "simmer_watchlist",
        {"user_id": f"eq.{user['id']}", "symbol": f"eq.{sym}"})
    if not ok:
        raise HTTPException(502, "watchlist delete failed")
    _nudge_listeners(request)
    return {"symbol": sym, "deleted": True}


async def _row_expiration(user: dict, sym: str) -> str | None:
    rows = await supabase_admin.select_many(
        "simmer_watchlist", "expiration", {"user_id": f"eq.{user['id']}", "symbol": f"eq.{sym}"})
    return simmer_watcher._iso_date((rows or [{}])[0].get("expiration")) if rows else None


class WatchlistPatch(BaseModel):
    # `model_fields_set` distinguishes an EXPLICIT null (clear the pin → back
    # to engine auto-pick) from the field being absent — plain `is not None`
    # cannot, and "back to auto" would 422.
    expiration: str | None = Field(default=None, description="pin ONE expiry; explicit null clears")
    active: bool | None = None
    position: int | None = Field(default=None, ge=0, le=999)


@router.patch("/simmer/watchlist/{symbol}")
async def patch_watchlist(symbol: str, body: WatchlistPatch, request: Request,
                          user: dict = Depends(require_simmer_access)):
    """Update expiration pin / active / display position on the caller's row."""
    sym = (symbol or "").strip().upper()
    if not re.fullmatch(r"[A-Z.\-]{1,10}", sym):
        raise HTTPException(422, f"invalid symbol {symbol!r}")
    values: dict = {}
    if "expiration" in body.model_fields_set:
        if body.expiration is None:
            values["expiration"] = None        # clear the pin → engine auto-picks
        else:
            await _validate_symbol(request, sym, body.expiration)  # 422 if unlisted
            values["expiration"] = str(body.expiration)[:10]
    if body.active is not None:
        values["active"] = bool(body.active)
    if body.position is not None:
        values["position"] = int(body.position)
    if not values:
        raise HTTPException(422, "nothing to update")
    # A deliberate edit also claims the row as the user's (see post_watchlist) so
    # the EOD RQ reset won't delete a name the user pinned/toggled.
    values["source"] = "user"
    ok = await supabase_admin.update_rows(
        "simmer_watchlist",
        {"user_id": f"eq.{user['id']}", "symbol": f"eq.{sym}"}, values)
    if not ok:
        raise HTTPException(502, "watchlist update failed")
    if "active" in values:
        _nudge_listeners(request)              # switched on / off: listened to or not
    if "expiration" in values or values.get("active"):
        # the row's own pin as it now stands (an `active` switch alone leaves it as it was)
        exp_now = values["expiration"] if "expiration" in values else await _row_expiration(user, sym)
        await _first_reading(request, sym, exp_now)
    return {"symbol": sym, "updated": sorted(values)}


# ── Analyze / expirations ───────────────────────────────────────────────────
@router.get("/simmer/analyze/{symbol}", dependencies=_SETUP_GATE)
async def analyze(symbol: str, request: Request,
                  expiration: str | None = Query(default=None),
                  earnings: str = Query(default="on"),
                  user: dict = Depends(require_simmer_access)):
    """On-demand cook — the SAME function the watcher's sweep calls
    (`simmer_watcher.analyze_symbol`), with persist=False so an on-demand call
    never adds engine-verdict rows to the calibration tables."""
    # Use the SWEEP's provider when the loop has published one — analyze must
    # run on the same data source as the sweep (tradier fallback pre-loop).
    source = simmer_state.provider or _tradier(request)
    db = _db(request)

    # ── Market-closed freeze ────────────────────────────────────────────────
    # When the market is closed, readiness must NOT recompute off dead
    # after-hours quotes (that flickers a card across the ready band and can't
    # produce an alert). Serve the last stored verdict instead — the card shows
    # exactly what it showed at the close.
    #
    # If nothing is stored for this (symbol, expiration) — a freshly rolled/added
    # name, or an ad-hoc expiration a user typed — we still return a computed
    # envelope so the card doesn't hang, but with persist=False: this route NEVER
    # writes engine-verdict rows (that stays the sweep's job — it owns the roll
    # AND the one-time persist, in the same pass). Otherwise a user walking a
    # symbol's listed expirations while closed would seed the shared readiness
    # table — that calibration_grades — with dead-quote rows.
    if not simmer_state.market_open:
        last = _readiness_for(symbol.upper(), expiration)
        if last is None and expiration and db is not None:
            last = await asyncio.to_thread(
                db.latest_simmer_readiness, symbol.upper(), expiration)
        # Age-bound the freeze: never serve a readiness older than
        # freeze_max_age_hours (a pin rolled onto a previously-seen expiry can
        # resurrect a weeks-old verdict). Too old → fall through and recompute.
        max_age = float(simmer_config.cadence().get("freeze_max_age_hours", 96))
        if last is not None and not simmer_watcher._readiness_too_old(last, max_age):
            return last                    # frozen: last in-hours verdict stands
        # else: no stored row, or stale → provisional (unpersisted) recompute.

    try:
        env = await simmer_watcher.analyze_symbol(
            source, db, symbol, expiration,
            regime=await simmer_watcher.regime_now(source),
            # Same cross-sectional peers the sweep uses, so on-demand /analyze
            # and the scheduled sweep agree (the cold-start VRP bootstrap).
            peer_vrp=[v for v in simmer_state.peer_iv_rv.values() if v is not None],
            # ?earnings=off → "ignore" view (pure ex-earnings decision); on/default
            # → "consider" (fold the bias; a no-go holds the name back). Neither
            # shows a hard earnings veto — both verdicts also ride on env.earnings_alt.
            earnings_view=("ignore" if earnings.lower() == "off" else "consider"),
            # On-demand NEVER persists — calibration rows come only from the sweep.
            persist=False)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except RuntimeError as e:
        raise HTTPException(404, str(e))
    return env


def _bias_stale(row: dict | None, ttl: float) -> bool:
    if not row:
        return True
    # Use computed_at, NOT updated_at: updated_at is DuckDB now(), which lands in
    # a TIMESTAMP column in the session's LOCAL tz. Reading either as UTC below
    # would shrink the TTL by the host's UTC offset (6h cache → ~2h on US/Eastern;
    # always-stale on US/Pacific, re-billing Gemini every request).
    # This is only correct because the writer stamps computed_at as NAIVE UTC —
    # see earnings_engine.analyze(). Binding an aware datetime there silently
    # reintroduces the bug, so keep the two sides in step.
    ts = row.get("computed_at")
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts)
        except ValueError:
            return True
    if not isinstance(ts, datetime):
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds() > ttl


@router.post("/simmer/research/{symbol}/refresh")
async def refresh_research(symbol: str, request: Request,
                           expiration: str | None = Query(default=None),
                           user: dict = Depends(require_simmer_access)):
    """Force a tier-1 research re-pull for a symbol (bypasses TTLs) — e.g. to
    populate the next-earnings date right after enabling the feed, instead of
    waiting for the 24h catalyst TTL. Returns the resolved earnings date.

    With `?expiration=YYYY-MM-DD`, ALSO persists a readiness row for that
    (symbol, expiration) so a freshly-added / pinned card stops showing
    "pending" without waiting for the next sweep.

    ADMIN-ONLY: it bypasses every cache TTL, re-hits Alpaca/Yahoo/Gemini, and
    (with expiration) writes a calibration row — an operator tool, not something
    a regular consumer may hammer."""
    if str(user.get("id")) not in ("admin", "dev-local"):
        raise HTTPException(403, "admin only")
    sym = symbol.upper()
    if not re.fullmatch(r"[A-Z.\-]{1,10}", sym):
        raise HTTPException(422, "invalid symbol")
    db = _db(request)
    provider = simmer_state.provider or _tradier(request)
    research = await simmer_watcher.load_research(db, sym, provider, force=True)
    result: dict = {
        "symbol": sym,
        "earnings_date": simmer_watcher._earnings_date_from_research(research),
        "catalysts": research.get("_catalysts"),
    }
    if expiration:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expiration):
            raise HTTPException(422, "expiration must be YYYY-MM-DD")
        try:
            env = await simmer_watcher.analyze_symbol(
                provider, db, sym, expiration, regime=await simmer_watcher.regime_now(provider),
                peer_vrp=[v for v in simmer_state.peer_iv_rv.values() if v is not None],
                persist=True)   # persist so the card fills in immediately
        except ValueError as e:
            raise HTTPException(422, str(e))
        except RuntimeError as e:
            raise HTTPException(404, str(e))
        result["persisted_expiration"] = expiration
        result["decision"] = env.get("decision")
        result["score"] = env.get("score")
        result["veto_reasons"] = env.get("veto_reasons")
    return result


@router.get("/simmer/earnings/{symbol}")
async def earnings_bias(symbol: str, request: Request,
                        refresh: bool = Query(default=False),
                        user: dict = Depends(require_simmer_access)):
    """The earnings-mode verdict for a symbol's next earnings window. Reads the
    cache; computes on demand (Alpaca news → Gemini bias) when missing/stale or
    ?refresh=1. This is the ONLY place Gemini is called for earnings — the sweep
    reads the cache only. Returns {in_window, earnings_date, bias}."""
    symbol = symbol.upper()
    db = _db(request)
    research = await asyncio.to_thread(db.get_simmer_research, symbol)
    edate = simmer_watcher._earnings_date_from_research(research or {})
    if not edate:
        return {"symbol": symbol, "in_window": False, "earnings_date": None, "bias": None}

    row = await asyncio.to_thread(db.get_simmer_earnings_bias, symbol, edate)
    ttl = float(simmer_config.earnings().get("bias_ttl_seconds", 21600))
    if refresh or _bias_stale(row, ttl):
        analyzer = build_earnings_analyzer(get_settings())
        try:
            verdict = await analyzer.analyze(symbol, edate)
        finally:
            await analyzer.aclose()          # don't leak the Alpaca httpx client
        await asyncio.to_thread(db.upsert_simmer_earnings_bias, {
            **verdict, "reasons": json.dumps(verdict.get("reasons") or [])})
        row = await asyncio.to_thread(db.get_simmer_earnings_bias, symbol, edate)

    if row and isinstance(row.get("reasons"), str):
        try:
            row["reasons"] = json.loads(row["reasons"])
        except ValueError:
            row["reasons"] = []
    return {"symbol": symbol, "in_window": True, "earnings_date": edate, "bias": row}


@router.get("/simmer/expirations/{symbol}", dependencies=_GATE + _SETUP_GATE)
async def expirations(symbol: str, request: Request):
    tradier = _tradier(request)
    exps = await tradier.option_expirations(symbol.upper())
    listed = sorted({str(e)[:10] for e in exps or [] if e})
    if not listed:
        raise HTTPException(404, f"no expirations for {symbol.upper()}")
    g = simmer_config.gates()
    lo, hi = float(g["dte_min"]), float(g["dte_max"])
    in_window = [e for e in listed if lo <= _dte(e) <= hi]
    recommended = simmer_watcher.choose_expiration(listed, None, g)
    return {
        "symbol": symbol.upper(),
        "dte_window": [lo, hi],
        "expirations": [
            {"date": e, "dte": _dte(e), "in_window": e in in_window,
             "recommended": e == recommended}
            for e in listed if _dte(e) >= 0
        ],
    }


# ── Alerts ──────────────────────────────────────────────────────────────────
@router.get("/simmer/alerts")
async def get_alerts(user: dict = Depends(require_simmer_access),
                     limit: int = Query(default=50, ge=1, le=200),
                     offset: int = Query(default=0, ge=0),
                     unacknowledged_only: bool = Query(default=False)):
    filters = {"user_id": f"eq.{user['id']}", "replaced_at": "is.null"}   # history stays in the table
    if unacknowledged_only:
        filters["acknowledged"] = "eq.false"
    rows = await supabase_admin.select_many(
        "simmer_alerts",
        "id,symbol,expiration,score,state,structure,payload,acknowledged,created_at,replaces",
        filters, order="created_at.desc", limit=limit, offset=offset)
    taken_over = {r["replaces"] for r in rows or [] if r.get("replaces")}
    if taken_over:      # its replacement is on screen, the marking just hasn't landed yet
        rows = [r for r in rows if r["id"] not in taken_over]
    return {"alerts": rows or [], "limit": limit, "offset": offset,
            "supabase": rows is not None}


_UUID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")


class AlertAck(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=200)


@router.post("/simmer/alerts/ack")
async def ack_alerts(body: AlertAck, user: dict = Depends(require_simmer_access)):
    ids = [i.strip() for i in body.ids if i and _UUID_RE.fullmatch(i.strip())]
    if not ids:
        raise HTTPException(422, "no valid alert ids")
    ok = await supabase_admin.update_rows(
        "simmer_alerts",
        {"user_id": f"eq.{user['id']}", "id": f"in.({','.join(ids)})"},
        {"acknowledged": True})
    return {"acknowledged": ids if ok else [], "ok": ok}


# ── News (Phase 3a — read-only view over simmer_news + research cache) ──────
@router.get("/simmer/news/{symbol}", dependencies=_GATE)
async def simmer_news_endpoint(symbol: str, request: Request):
    """Last-24h scored news CLUSTERS for one symbol (deduped — one entry per
    wire story, `breadth` = syndication count), plus the trailing sentiment
    aggregate and velocity state from the tier-1 research cache. Read-only:
    ingestion/scoring happens only in the watcher's news refresh."""
    sym = (symbol or "").strip().upper()
    if not sym or not re.fullmatch(r"[A-Z.\-]{1,10}", sym):
        raise HTTPException(422, f"invalid symbol {symbol!r}")
    db = _db(request)
    if db is None:
        raise HTTPException(500, "database not initialized")
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=24)
    rows = await asyncio.to_thread(simmer_news.fetch_news_since, db, sym, since)

    clusters: dict[str, dict] = {}
    for r in rows:                                # rows arrive oldest-first
        ck = r.get("cluster_key") or r.get("article_id")
        c = clusters.get(ck)
        if c is None:
            c = clusters[ck] = {
                "cluster_key": ck,
                "headline": r.get("headline"),     # representative = earliest
                "url": r.get("url"),
                "source": r.get("source"),
                "published_at": r.get("published_at"),
                "breadth": 0,
                "_scores": [],
            }
        c["breadth"] += 1
        if r.get("sentiment") is not None:
            c["_scores"].append(float(r["sentiment"]))
    out_clusters = []
    for c in sorted(clusters.values(),
                    key=lambda c: str(c.get("published_at")), reverse=True):
        scores = c.pop("_scores")
        c["sentiment"] = round(sum(scores) / len(scores), 4) if scores else None
        pub = c.get("published_at")
        if isinstance(pub, datetime):
            c["published_at"] = pub.replace(tzinfo=timezone.utc).isoformat() \
                .replace("+00:00", "Z")
        out_clusters.append(c)

    research = await asyncio.to_thread(db.get_simmer_research, sym) or {}
    news_at = research.get("news_at")
    if isinstance(news_at, datetime):
        news_at = news_at.replace(tzinfo=timezone.utc).isoformat() \
            .replace("+00:00", "Z")
    return {
        "symbol": sym,
        "window_hours": 24,
        "clusters": out_clusters,
        "aggregate": {"sentiment_score": research.get("sentiment_score"),
                      "sentiment_n": research.get("sentiment_n"),
                      "news_at": news_at},
        "velocity": {"p": research.get("velocity_p"),
                     "tier": research.get("velocity_tier")},
    }


# ── Outcomes ────────────────────────────────────────────────────────────────
@router.get("/simmer/outcomes/summary", dependencies=_GATE)
async def outcomes_summary(request: Request):
    """Aggregate paper-outcome stats. ENGINE verdicts only — outcome rows are
    keyed to readiness rows the watcher wrote without any user's settings, so
    these numbers are comparable across every user configuration."""
    db = _db(request)
    if db is None:
        raise HTTPException(500, "database not initialized")
    summary = await asyncio.to_thread(db.fetch_simmer_outcome_summary)
    summary["basis"] = "engine_verdicts_only"
    summary["last_run_at"] = simmer_state.last_outcome_run_at
    return summary


@router.get("/simmer/history/{symbol}", dependencies=_GATE)
async def readiness_history(symbol: str, request: Request,
                            days: int = 30, limit: int = 240,
                            bucket: str = "day"):
    """Readiness sweeps for one symbol over time, each with its paper outcome.

    Feeds the expanded card's history chart. Like /simmer/outcomes/summary these
    are ENGINE verdicts — rows the watcher wrote without any user's settings —
    so two users comparing the same ticker see the same history.

    Vetoed sweeps are included with score=null: the refusals are the product,
    and dropping them would draw a flattering line through the gaps.

    bucket defaults to "day" — one bar per calendar day. The watcher sweeps every
    ~5 min, so raw rows overflow any sane limit: a 30-day window is ~8,600 rows,
    and the old raw default silently returned the newest 240 (~20 hours) behind a
    "last 30d" label. Pass bucket=raw for every sweep.
    """
    db = _db(request)
    if db is None:
        raise HTTPException(500, "database not initialized")
    days = max(1, min(int(days), 365))
    limit = max(1, min(int(limit), 1000))
    bucket = "raw" if str(bucket).lower() == "raw" else "day"
    rows = await asyncio.to_thread(
        db.simmer_readiness_history, symbol, days, limit, bucket)

    # Hit rate over RESOLVED signals only. A signal with no outcome row yet is
    # not a miss — its expiry hasn't passed — so it must not dilute the rate.
    resolved = [r for r in rows if r.get("held") is not None]
    held = sum(1 for r in resolved if r.get("held"))
    return {
        "symbol": symbol.upper(),
        "days": days,
        "bucket": bucket,
        "rows": rows,
        "resolved": len(resolved),
        "held": held,
        "hit_rate": (held / len(resolved)) if resolved else None,
        "basis": "engine_verdicts_only",
    }


# ── Settings (validated + clamped server-side, written service-role) ────────
_ALLOWED_STRICTNESS = ("relaxed", "balanced", "strict")


def sanitize_settings(payload: dict) -> dict:
    """Clamp bounded knobs, reject locked-gate overrides with 422 (never a
    silent ignore — see docs/simmer_path_a_spec.md, 'User settings and overrides')."""
    out: dict = {}
    # Keys are the simmer_settings COLUMN names (migration 0010) — not the
    # engine-internal gates() keys (dte_min/dte_max). A wrong key here doesn't
    # error locally: PostgREST 400s the whole upsert and settings silently stop
    # persisting. Pinned by tests/simmer/test_settings_schema.py.
    for k in ("min_score", "min_iv_percentile", "short_delta_min",
              "short_delta_max", "min_dte", "max_dte"):
        if payload.get(k) is not None:
            try:
                out[k] = simmer_config.clamp_setting(k, float(payload[k]))
            except (TypeError, ValueError):
                raise HTTPException(422, f"{k} must be a number")
    if "short_delta_min" in out and "short_delta_max" in out \
            and out["short_delta_min"] > out["short_delta_max"]:
        raise HTTPException(422, "short_delta_min must be <= short_delta_max")
    for k in ("min_dte", "max_dte", "max_concurrent"):
        if k in out:
            out[k] = int(out[k])
    # Mirror the migration's CHECK (max_dte > min_dte) with a readable 422
    # instead of letting PostgREST bubble an opaque constraint violation.
    if "min_dte" in out and "max_dte" in out and out["max_dte"] <= out["min_dte"]:
        raise HTTPException(422, "max_dte must be greater than min_dte")
    if payload.get("max_concurrent") is not None:
        try:
            out["max_concurrent"] = max(1, min(50, int(payload["max_concurrent"])))
        except (TypeError, ValueError):
            raise HTTPException(422, "max_concurrent must be an integer")
    # Watcher sweep cadence, in MINUTES (migration 0011). Range mirrors the DB
    # CHECK (1–60) so the upsert never bounces on a constraint. The watcher reads
    # the min across users as the global open-market cadence.
    if payload.get("sweep_interval") is not None:
        try:
            out["sweep_interval"] = max(1, min(60, int(payload["sweep_interval"])))
        except (TypeError, ValueError):
            raise HTTPException(422, "sweep_interval must be an integer (minutes)")
    if payload.get("structures_enabled") is not None:
        structs = payload["structures_enabled"]
        if not isinstance(structs, (list, tuple)) or \
                not set(structs) <= set(STRUCTURES) or not structs:
            raise HTTPException(
                422, f"structures_enabled must be a non-empty subset of "
                     f"{list(STRUCTURES)}")
        out["structures_enabled"] = list(structs)
    if payload.get("regime_strictness") is not None:
        rs = str(payload["regime_strictness"])
        if rs not in _ALLOWED_STRICTNESS:
            raise HTTPException(422, f"regime_strictness must be one of {_ALLOWED_STRICTNESS}")
        out["regime_strictness"] = rs
    if payload.get("risk_profile") is not None:
        rp = str(payload["risk_profile"])
        if rp not in ("conservative", "balanced", "aggressive"):
            raise HTTPException(422, "risk_profile must be conservative|balanced|aggressive")
        out["risk_profile"] = rp
    if payload.get("notify_email") is not None:
        out["notify_email"] = bool(payload["notify_email"])
    # which alerts are emailed while notify_email is on: {"email": {kind: bool}}. Nothing else
    # is kept in ``prefs``, and it is saved whole.
    if payload.get("prefs") is not None:
        boxes = payload["prefs"].get("email") if isinstance(payload["prefs"], dict) else None
        if not isinstance(boxes, dict) or not set(boxes) <= set(alert_mail.KINDS) \
                or not all(isinstance(v, bool) for v in boxes.values()):
            raise HTTPException(422, f"prefs must be {{email: {{kind: true|false}}}}, kinds {list(alert_mail.KINDS)}")
        out["prefs"] = {"email": dict(boxes)}
    if payload.get("notify_overnight") is not None:
        out["notify_overnight"] = bool(payload["notify_overnight"])
    # Overnight-movers toggles (docs/simmer_path_b_spec.md §C).
    if payload.get("import_rq_overnight") is not None:
        out["import_rq_overnight"] = bool(payload["import_rq_overnight"])
    if payload.get("overnight_analyze_all") is not None:
        out["overnight_analyze_all"] = bool(payload["overnight_analyze_all"])
    if payload.get("gate_overrides") is not None:
        overrides = payload["gate_overrides"]
        if not isinstance(overrides, dict):
            raise HTTPException(422, "gate_overrides must be an object")
        locked = set(simmer_config.LOCKED_GATES)
        toggleable = set(simmer_config.TOGGLEABLE_GATES)
        bad_locked = sorted(set(overrides) & locked)
        if bad_locked:
            raise HTTPException(
                422, f"gate(s) {bad_locked} are locked and cannot be overridden "
                     "(safety, not preference)")
        unknown = sorted(set(overrides) - toggleable)
        if unknown:
            raise HTTPException(
                422, f"unknown gate override(s) {unknown}; toggleable gates are "
                     f"{sorted(toggleable)}")
        out["gate_overrides"] = {k: bool(v) for k, v in overrides.items()}
    return out


@router.post("/simmer/settings")
async def post_settings(payload: dict, user: dict = Depends(require_simmer_access)):
    sanitized = sanitize_settings(payload or {})
    if not sanitized:
        raise HTTPException(422, "no recognised settings in payload")
    persisted = await supabase_admin.upsert_row(
        "simmer_settings", {"user_id": user["id"], **sanitized},
        on_conflict="user_id")
    if persisted and {"import_rq_overnight", "overnight_analyze_all"} & set(sanitized):
        try:
            await overnight.sync_user_overlay(str(user["id"]))
        except Exception:
            log.exception("RQ overlay sync failed after a settings change")
    return {"settings": sanitized, "persisted": persisted}


@router.get("/simmer/settings")
async def get_settings_endpoint(user: dict = Depends(require_simmer_access)):
    row = await supabase_admin._select_one(
        "simmer_settings", "user_id", str(user["id"]),
        "min_score,min_iv_percentile,min_dte,max_dte,short_delta_min,"
        "short_delta_max,notify_email,notify_overnight,risk_profile,structures_enabled,"
        "gate_overrides,regime_strictness,max_concurrent,sweep_interval,prefs,"
        "import_rq_overnight,overnight_analyze_all")
    return {"settings": row or {}, "email_fault": alert_mail.fault_of(str(user["id"])), "defaults": {
        "min_score": simmer_config.decision_bands()["ready"],
        "structures_enabled": list(STRUCTURES),
        "regime_strictness": "balanced",
        # Overnight movers: import OFF, analyze-intersection ON by default (see
        # migration 0027). The UI falls back to these when a row/column is absent.
        "import_rq_overnight": False,
        "overnight_analyze_all": True,
    }}


# ── Paper account (Performance tab) ─────────────────────────────────────────
# Every Simmer user has a $10,000 paper account that trades each Path B signal
# (app/simmer_paper.py). The page gets the account and every trade; the math
# (balance, week view, win rate) is done in the browser.

_BROKERS = ("webull", "tradier", "snaptrade")


def _paper_uid(user: dict) -> str:
    """A real account id. The admin-token / dev-bypass logins have none to trade on."""
    uid = str(user["id"])
    if uid in ("admin", "dev-local"):
        raise HTTPException(422, "the paper account needs a signed-in user account")
    return uid


@router.get("/simmer/paper")
async def get_paper(user: dict = Depends(require_simmer_access)):
    uid = _paper_uid(user)
    # Trades first, account second: a 07:00 roll-off landing in between then counts some
    # trades twice until the next load, instead of losing them from the balance.
    trades = await simmer_paper.select_all(        # every trade: the balance is the sum of all
        "simmer_paper_trades",
        "id,symbol,session_date,structure,expiration,short_strike,long_strike,qty,"
        "entry_credit,entry_at,entry_conf,entry_spot,exit_debit,exit_at,exit_spot,"
        "exit_reason,exit_call,pnl,status,source,kind,variant,entry_grade,exit_grade,"
        "entry_bias,exit_bias,bias_mode,bias_source,bias_changes,origin,"
        "entry_bid,entry_ask,exit_bid,exit_ask",
        {"user_id": f"eq.{uid}"}, "entry_at.desc,id.desc")
    carried = await simmer_paper.select_all(
        "simmer_paper_carried", "kind,variant,pnl,backtest_pnl,trades,wins",
        {"user_id": f"eq.{uid}"}, "kind.asc,variant.asc")
    bias_days = await simmer_paper.select_all(
        "simmer_market_bias", "session_date,mode,bias,source",
        {"user_id": f"eq.{uid}", "enabled": "eq.true"}, "session_date.desc")
    account = await simmer_paper.ensure_account(uid)
    if account is None or trades is None or carried is None or bias_days is None:
        raise HTTPException(503, "paper account unavailable — try again shortly")
    return {"account": {k: account.get(k) for k in
                        ("starting_balance", "paper_enabled", "broker", "created_at",
                         "watchlist_sl_pct", "watchlist_tp_pct")},
            "carried": carried, "bias_days": bias_days, "trades": trades}


# ── Market bias for today (docs/simmer_path_b_spec.md §9.2) ─────────
# Per user, per ET date: a new day starts on, on Auto (RQ breadth). Acts from 10:00 on that
# user's Path B alerts and the `bias` view of their paper account.
_BIAS_MODES = ("auto", "manual")
_BIAS_SOURCES = ("rq_breadth", "matrix")


def _bias_view(row: dict | None, day: str) -> dict:
    """Today's setting + what applies now + both live readings. A day with no row is
    on the default: on, Auto, RQ breadth."""
    row = row or simmer_watcher.BIAS_DEFAULT
    applies = simmer_watcher.resolve_bias(row)
    return {"session_date": day, "enabled": bool(row.get("enabled")),
            "mode": row.get("mode") or "auto", "source": row.get("source") or "rq_breadth",
            "bias": row.get("bias"), "applies": applies,
            "readings": direction.snapshot(),
            "from": f"{combiner.BIAS_FROM[0]}:{combiner.BIAS_FROM[1]:02d}"}


@router.get("/simmer/market-bias")
async def get_market_bias(user: dict = Depends(require_simmer_access)):
    uid, day = _paper_uid(user), overnight.session_date()
    rows = await supabase_admin.select_many(
        "simmer_market_bias", "enabled,mode,bias,source",
        {"user_id": f"eq.{uid}", "session_date": f"eq.{day}"})
    if rows is None:
        raise HTTPException(503, "market bias unavailable — try again shortly")
    return _bias_view(rows[0] if rows else None, day)


class MarketBiasPatch(BaseModel):
    enabled: bool
    mode: str = "auto"
    source: str = "rq_breadth"
    bias: str | None = None


@router.post("/simmer/market-bias")
async def set_market_bias(body: MarketBiasPatch, user: dict = Depends(require_simmer_access)):
    """Saves exactly what was chosen. Manual with nothing picked is allowed: it is on, but
    no bias applies until a label is picked."""
    uid, day = _paper_uid(user), overnight.session_date()
    if body.mode not in _BIAS_MODES:
        raise HTTPException(422, "mode must be auto or manual")
    if body.source not in _BIAS_SOURCES:
        raise HTTPException(422, "source must be rq_breadth or matrix")
    if body.bias is not None and body.bias not in combiner.BIAS_LABELS:
        raise HTTPException(422, f"bias must be one of {', '.join(combiner.BIAS_LABELS)}")
    row = {"user_id": uid, "session_date": day, "enabled": body.enabled, "mode": body.mode,
           "source": body.source, "bias": body.bias if body.mode == "manual" else None,
           "updated_at": datetime.now(timezone.utc).isoformat()}
    if not await supabase_admin.upsert_row("simmer_market_bias", row, "user_id,session_date"):
        raise HTTPException(503, "could not save — try again shortly")
    return _bias_view(row, day)


class PaperAccountPatch(BaseModel):
    paper_enabled: bool | None = None
    broker: str | None = None
    # news (watchlist) trades' exits, % of the entry premium; null = the default (25 / 40)
    watchlist_sl_pct: float | None = None
    watchlist_tp_pct: float | None = None


_WATCHLIST_EXITS = {"watchlist_sl_pct": (5.0, 90.0), "watchlist_tp_pct": (5.0, 500.0)}


@router.post("/simmer/paper/account")
async def set_paper_account(body: PaperAccountPatch,
                            user: dict = Depends(require_simmer_access)):
    uid = _paper_uid(user)
    if await simmer_paper.ensure_account(uid) is None:
        raise HTTPException(503, "paper account unavailable — try again shortly")
    values: dict = {}
    if body.paper_enabled is not None:
        values["paper_enabled"] = body.paper_enabled
    if "broker" in body.model_fields_set:
        if body.broker is not None and body.broker not in _BROKERS:
            raise HTTPException(422, f"broker must be one of {', '.join(_BROKERS)}")
        values["broker"] = body.broker
    for key, (lo, hi) in _WATCHLIST_EXITS.items():
        if key in body.model_fields_set:
            v = getattr(body, key)
            if v is not None and not (lo <= v <= hi and v == v):
                raise HTTPException(422, f"{key} must be between {lo:g} and {hi:g}")
            values[key] = None if v is None else round(float(v), 2)
    if values and not await supabase_admin.update_rows(
            "simmer_paper_accounts", {"user_id": f"eq.{uid}"}, values):
        raise HTTPException(503, "could not save — try again shortly")
    return {"saved": values}


# ── Live trading (spec §10): one live account per user, tested before it trades ──

from .. import simmer_live, simmer_snaptrade                      # noqa: E402

_LIVE_ORDER_COLS = ("id,session_date,symbol,structure,expiration,short_strike,long_strike,qty,label,"
                    "status,open_limit,open_fill,opened_at,close_limit,close_fill,closed_at,close_reason,"
                    "pnl,error,created_at")


def _live_key(sel: dict | None) -> str | None:
    if not sel or not sel.get("target"):
        return None
    if sel["target"] == "house":
        return "house"
    if sel["target"] == "snaptrade":
        return f"st:{sel.get('snaptrade_account_id')}"
    return f"bc:{sel.get('broker_config_id')}"


def _live_selected(sel: dict | None, opts: list[dict] | None = None) -> dict | None:
    if not sel or not sel.get("target"):
        return None
    key = _live_key(sel)
    now = next((o for o in opts or [] if o.get("key") == key), None)   # today's name for it
    label = " · ".join(x for x in (now["label"], now.get("detail")) if x) if now else (sel.get("label") or "")
    return {"key": key, "target": sel["target"], "label": label,
            "test_status": sel.get("test_status") or "untested", "test_detail": sel.get("test_detail") or "",
            "tested_at": sel.get("tested_at")}


@router.get("/simmer/live")
async def get_live(user: dict = Depends(require_simmer_access)):
    uid = _paper_uid(user)
    try:
        opts = await simmer_live.options(uid)
        sel = await simmer_live.get_selection(uid)
    except simmer_live.LiveError as e:
        raise HTTPException(503, str(e))
    orders = await supabase_admin.select_many(
        "simmer_live_orders", _LIVE_ORDER_COLS, {"user_id": f"eq.{uid}"}, order="created_at.desc", limit=60)
    try:
        linked = bool(simmer_snaptrade.configured() and await simmer_snaptrade.user(uid))
    except simmer_snaptrade.SnapTradeError:
        linked = False
    return {"admin": simmer_live.is_admin(uid), "live_orders_on": get_settings().simmer_live_orders,
            "snaptrade": {"configured": simmer_snaptrade.configured(), "linked": linked},
            "options": opts, "selected": _live_selected(sel, opts), "orders": orders or [],
            "rq_only": (sel or {}).get("rq_only") is not False}


class LiveSelect(BaseModel):
    key: str | None = None


@router.post("/simmer/live/select")
async def select_live(body: LiveSelect, user: dict = Depends(require_simmer_access)):
    """Pick the one live account, or none (key null). Open live positions still close."""
    uid = _paper_uid(user)
    try:
        return {"selected": _live_selected(await simmer_live.select(uid, body.key))}
    except simmer_live.LiveError as e:
        raise HTTPException(422, str(e))


class LiveRqOnly(BaseModel):
    on: bool


@router.post("/simmer/live/rq-only")
async def set_live_rq_only(body: LiveRqOnly, user: dict = Depends(require_simmer_access)):
    """"RQ tickers only" on: live copies only RQ trades. Off: every trade the paper account
    takes (Path A2's watchlist trades too), credit or debit."""
    uid = _paper_uid(user)
    try:
        return {"rq_only": await simmer_live.set_rq_only(uid, body.on)}
    except simmer_live.LiveError as e:
        raise HTTPException(422, str(e))


@router.post("/simmer/live/test")
async def test_live(request: Request, user: dict = Depends(require_simmer_access)):
    """Broker check of a test spread (nothing placed). Green = live orders may go."""
    uid = _paper_uid(user)
    wait = simmer_live.test_cooldown(uid)
    if wait:
        raise HTTPException(429, f"Just tested — try again in {wait}s")
    provider = simmer_state.provider            # the market-data provider (expirations/quote/chain)
    if provider is None:
        raise HTTPException(503, "Simmer is still starting — try the test again in a minute")
    try:
        return {"selected": _live_selected(await simmer_live.test(uid, provider))}
    except simmer_live.LiveError as e:
        raise HTTPException(422, str(e))


_MAX_BROKERS = 10


class LiveBroker(BaseModel):
    broker: str
    tradier_token: str | None = Field(default=None, max_length=200)
    tradier_account_id: str | None = Field(default=None, max_length=40)
    tradier_env: str = "production"
    webull_app_key: str | None = Field(default=None, max_length=200)
    webull_app_secret: str | None = Field(default=None, max_length=400)


@router.post("/simmer/live/brokers")
async def add_live_broker(body: LiveBroker, user: dict = Depends(require_simmer_access)):
    """Add a broker by key/secret (the same encrypted broker_configs Matrix uses). Added
    inactive and simmer_only, so Matrix/Torque's default lookup never picks it. Pick it,
    then test it."""
    uid = _paper_uid(user)
    row: dict = {"user_id": uid, "broker": body.broker, "is_active": False, "simmer_only": True}
    if body.broker == "tradier":
        if not (body.tradier_token or "").strip():
            raise HTTPException(422, "Tradier needs an access token")
        if body.tradier_env not in ("production", "sandbox"):
            raise HTTPException(422, "environment must be production or sandbox")
        row.update(tradier_token=body.tradier_token.strip(), tradier_env=body.tradier_env,
                   tradier_account_id=(body.tradier_account_id or "").strip() or None)
    elif body.broker == "webull":
        if not ((body.webull_app_key or "").strip() and (body.webull_app_secret or "").strip()):
            raise HTTPException(422, "Webull needs an app key and an app secret")
        row.update(webull_app_key=body.webull_app_key.strip(), webull_app_secret=body.webull_app_secret.strip())
    else:
        raise HTTPException(422, "broker must be tradier or webull")
    have = await supabase_admin.select_many(
        "broker_configs", "broker,tradier_env,token_last4,webull_app_key_last4", {"user_id": f"eq.{uid}"})
    if have is None:
        raise HTTPException(503, "could not read your brokers — try again shortly")
    if len(have) >= _MAX_BROKERS:
        raise HTTPException(422, f"at most {_MAX_BROKERS} brokers per account")
    last4 = (row.get("tradier_token") or row.get("webull_app_key") or "")[-4:]
    if any((h.get("broker") or "tradier") == body.broker
           and (h.get("token_last4") if body.broker == "tradier" else h.get("webull_app_key_last4")) == last4
           and (body.broker != "tradier" or (h.get("tradier_env") or "production") == body.tradier_env)
           for h in have):
        raise HTTPException(409, "that broker key is already saved")
    if not await supabase_admin.insert_row("broker_configs", row):
        raise HTTPException(503, "could not save the broker — try again shortly")
    try:
        return {"options": await simmer_live.options(uid)}
    except simmer_live.LiveError as e:
        raise HTTPException(503, str(e))


class LiveConnect(BaseModel):
    reconnect: str | None = Field(default=None, max_length=64)   # a disabled connection to repair


@router.post("/simmer/live/connect")
async def connect_live(body: LiveConnect, user: dict = Depends(require_simmer_access)):
    """SnapTrade's sign-in page for another broker. A broker linked here also shows in
    Reflex for a user who already has a Reflex link (one SnapTrade user)."""
    uid = _paper_uid(user)
    if not simmer_snaptrade.configured():
        raise HTTPException(503, "Connecting brokers isn't set up on this server yet")
    try:
        pu, secret = await simmer_snaptrade.ensure_user(uid)
        simmer_snaptrade.forget_accounts(pu)    # back from the sign-in → a fresh account list
        again = body.reconnect or ""
        if again and again not in await simmer_snaptrade.connection_ids(pu, secret):
            raise HTTPException(404, "that broker link isn't yours")
        url = await simmer_snaptrade.connect_link(
            pu, secret, f"{get_settings().simmer_app_url}/performance?tab=brokerage&linked=1", again)
    except simmer_snaptrade.SnapTradeError as e:
        raise HTTPException(502, e.public)
    return {"url": url}
