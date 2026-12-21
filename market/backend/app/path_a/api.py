"""Path A HTTP routes (spec §9, §12.1) — an APIRouter that is NOT mounted yet.

    POST /simmer/path-a/events    webhook intake: HMAC only (no user auth), 64 KB cap
    GET  /simmer/path-a/status    admin only — loop status + intake counters
    GET  /simmer/path-a/signals   admin only — recent decisions (trading calls)

Status and signals use ``app.auth.require_admin`` — the same admin-only gate as
Simmer's ``/simmer/overnight/resync`` — never the Simmer user-access gate: signals
are trading calls and no user may see them (brief rule 9).

Dependencies come from ``request.app.state`` (set by the lifespan when the lead
wires Path A in, with the owner's go):
    path_a_intake  webhook.WebhookIntake
    path_a_loop    the loop (``submit_event`` / ``status``) — may be absent
    path_a_store   store.PathAStore
Absent intake / store → 503. ``build_router(...)`` takes getters so tests (and a
future separate Simmer service) can inject them directly.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.auth import require_admin

from .webhook import MAX_BODY_BYTES

log = logging.getLogger("edgelane.path_a.api")

PREFIX = "/simmer/path-a"

Getter = Callable[[Request], Any]


def _state(name: str) -> Getter:
    return lambda request: getattr(request.app.state, name, None)


async def read_capped_body(request: Request, cap: int = MAX_BODY_BYTES) -> Optional[bytes]:
    """The raw body, or None once it exceeds ``cap`` bytes (stops reading there)."""
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > cap:
                return None
        except ValueError:
            return None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > cap:
            return None
    return bytes(buf)


def build_router(*, get_intake: Getter = _state("path_a_intake"),
                 get_loop: Getter = _state("path_a_loop"),
                 get_store: Getter = _state("path_a_store")) -> APIRouter:
    router = APIRouter()

    @router.post(f"{PREFIX}/events")
    async def path_a_events(request: Request):
        """Webhook intake — authenticated by HMAC over the raw body only."""
        body = await read_capped_body(request)
        if body is None:
            return JSONResponse({"ok": False, "error": "body too large"}, status_code=413)
        intake = get_intake(request)
        if intake is None:
            return JSONResponse({"ok": False, "error": "path a intake is not running"},
                                status_code=503)
        loop = get_loop(request)
        submit = getattr(loop, "submit_event", None) if loop is not None else None
        res = await intake.handle(dict(request.headers), body, submit=submit)
        return JSONResponse(res.body, status_code=res.status)

    @router.get(f"{PREFIX}/status", dependencies=[Depends(require_admin)])
    async def path_a_status(request: Request):
        loop = get_loop(request)
        intake = get_intake(request)
        out: dict = {"loop": None, "intake": None}
        if loop is not None:
            try:
                out["loop"] = loop.status()
            except Exception as exc:
                log.error("[path_a] status failed: %s", type(exc).__name__)
                out["loop"] = {"error": "status unavailable"}
        if intake is not None:
            out["intake"] = intake.stats()
        return out

    @router.get(f"{PREFIX}/signals", dependencies=[Depends(require_admin)])
    async def path_a_signals(request: Request,
                             ticker: Optional[str] = Query(default=None, max_length=10,
                                                           pattern=r"^[A-Za-z][A-Za-z0-9.\-]*$"),
                             limit: int = Query(default=100, ge=1, le=1000)):
        store = get_store(request)
        if store is None:
            raise HTTPException(503, "path a store is not configured")
        rows = await store.recent_signals(limit=limit, ticker=ticker.upper() if ticker else None)
        if rows is None:
            raise HTTPException(503, "signals unavailable")
        return {"signals": rows, "count": len(rows)}

    return router


#: The router the lead mounts (``app.include_router(router)``) at wiring time.
router = build_router()
