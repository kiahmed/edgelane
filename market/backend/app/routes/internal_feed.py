"""Level Engine data feed — `GET /internal/feed/{symbol}` (docs/matrix_spec.md (Level Engine) §3.2).

The level-engine container never calls Tradier; it reads what this backend's
poller already fetched. Port 8789 is what the Cloudflare tunnel serves (and is
published on the host), so this route IS internet-reachable and is locked down
here, in code:

  * header `X-Internal-Token` must match `INTERNAL_FEED_TOKEN`
    (`hmac.compare_digest` on bytes);
  * **fails closed** — a blank `INTERNAL_FEED_TOKEN` 404s every request;
  * any request carrying `Cf-Connecting-Ip` or `Cf-Ray` (i.e. it came through
    the tunnel) is refused even with a valid token;
  * every refusal is a plain `404 {"detail": "Not Found"}`, indistinguishable
    from a route that doesn't exist; not in the OpenAPI schema.

No user-session dependency (no JWT / entitlement), and the payload is market
data only — no account, user or broker fields, no `_`-prefixed internals.

Not ready (auth passed, but no snapshot yet, an old one while the market is open, or LEVEL_FEED_ENABLED is off so
no chain is cached): `503 {"error": "no snapshot yet"}` — a distinct status
the level engine treats as "stale, skip this tick" without confusing it with
a refused request.
"""
from __future__ import annotations

import asyncio
import hmac
from datetime import datetime, timedelta, timezone
from time import monotonic

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from fastapi.responses import JSONResponse

from ..config import get_settings
from ..poller import snapshot_stale, state as poller_state

router = APIRouter()

_TUNNEL_HEADERS = ("cf-connecting-ip", "cf-ray")


def _not_found() -> HTTPException:
    # Same body FastAPI returns for an unknown path.
    return HTTPException(status_code=404, detail="Not Found")


def _authorised(request: Request) -> bool:
    token = (get_settings().internal_feed_token or "").strip()
    if not token:
        return False
    if any(h in request.headers for h in _TUNNEL_HEADERS):
        return False
    presented = request.headers.get("x-internal-token") or ""
    if not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), token.encode("utf-8"))


def _with_mid(c: dict) -> dict:
    out = dict(c)
    try:
        bid = float(c.get("bid") or 0.0)
        ask = float(c.get("ask") or 0.0)
    except (TypeError, ValueError):
        bid = ask = 0.0
    out["mid"] = (bid + ask) / 2.0 if bid > 0 and ask > 0 else None
    return out


def _prevclose(sym: str) -> float | None:
    return (poller_state.latest_quote_by_symbol.get(sym) or {}).get("prevclose")


def build_feed(symbol: str) -> dict | None:
    """The feed payload for `symbol`, or None when nothing is cached yet.
    Read synchronously (no await) so every field comes from the same poll."""
    snap = poller_state.latest_by_symbol.get(symbol)
    contracts = poller_state.latest_contracts_by_symbol.get(symbol)
    if not snap or contracts is None or snapshot_stale(symbol):
        return None             # stale: the engine must not trade on old prices as if live
    return {
        "symbol": symbol,
        "ts": snap.get("ts"),
        "spot": snap.get("spot"),
        "expiration": snap.get("expiration"),
        "dte": snap.get("dte"),
        "expected_move": snap.get("expected_move"),
        "contracts": [_with_mid(c) for c in contracts],
        "bias": snap.get("bias"),
        "engine_pick": snap.get("engine_pick"),
        "spy_spot": poller_state.latest_spy_spot,
        "spx_prevclose": _prevclose("SPX"),
        "spy_prevclose": _prevclose("SPY"),
        "market_open": poller_state.market_open,
        "market_reason": poller_state.market_reason,
    }


@router.get("/internal/feed/{symbol}", include_in_schema=False)
async def internal_feed(symbol: str, request: Request):
    if not _authorised(request):
        raise _not_found()
    poller_state.level_feed_asked_at = monotonic()      # the engine is up: keep polling for it
    payload = build_feed((symbol or "").upper())
    if payload is None:
        return JSONResponse(status_code=503, content={"error": "no snapshot yet"})
    return payload


# ---- retention: `make db-prune` (tools/db_prune.py) ----------------------
# Destructive, so stricter than the feed: same token + no-tunnel rules, AND the
# caller must be on loopback — the tool runs `docker exec <backend> curl
# http://127.0.0.1:…`. Another container on the Docker network (the tunnel
# connector included) is refused. DuckDB allows one writer process, which is
# why this runs inside the backend rather than from the host.
_LOOPBACK = ("127.0.0.1", "::1")


class PruneBody(BaseModel):
    engine: str = Field(pattern="^(legacy|simmer)$")
    days: int | None = Field(default=None, ge=0, le=3650)
    skip: list[str] = Field(default_factory=list, max_length=32)
    dry: bool = True
    all: bool = False           # legacy with no `days` deletes its whole history: opt-in


@router.post("/internal/prune", include_in_schema=False)
async def internal_prune(body: PruneBody, request: Request):
    if not _authorised(request) or (request.client and request.client.host) not in _LOOPBACK:
        raise _not_found()
    if body.engine == "simmer" and body.days is None:
        raise HTTPException(400, "simmer needs DAYS (its tables are live data)")
    if body.engine == "legacy" and body.days is None and not body.all and not body.dry:
        raise HTTPException(400, "legacy with no DAYS deletes all its history — pass ALL=1")
    from .. import main as _main
    db = getattr(_main, "_db", None)
    if db is None:
        raise HTTPException(503, "db not ready")
    before = (datetime.now(timezone.utc) - timedelta(days=body.days)) if body.days is not None else None
    return await asyncio.to_thread(db.prune, body.engine, before, skip=tuple(body.skip),
                                   dry=body.dry)
