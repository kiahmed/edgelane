"""Retention: `make db-prune` (tools/db_prune.py) → `POST /internal/prune`, and the internal-token check.

Shared by both backends: each mounts it over its own DuckDB file. DuckDB allows one writer
process, which is why this runs inside the backend rather than from the host.

Internal routes need `X-Internal-Token` = `INTERNAL_FEED_TOKEN` (blank refuses everything),
never through the Cloudflare tunnel, and every refusal is a plain 404. Pruning deletes, so it
is stricter than the level-engine feed: the caller must ALSO be on loopback — the tool runs
`docker exec <backend> curl http://127.0.0.1:…`. Another container on the Docker network (the
tunnel connector included) is refused.
"""
from __future__ import annotations

import asyncio
import hmac
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..config import get_settings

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
