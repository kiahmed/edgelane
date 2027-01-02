"""HTTP surface of the Path A2 listeners (spec §18.7). Simmer admin only.

    GET  /simmer/path-a/listen/access          {"admin": bool} for the signed-in user
                                               (the UI shows the page link off this)
    GET  /simmer/path-a/listen/overview        listener health, tickers, stories
    GET  /simmer/path-a/listen/ticker/{symbol} one ticker: sources, story, items + steps
    GET  /simmer/path-a/listen/report?days=5   Stage 1 numbers (lead times, outcomes)
    GET  /simmer/path-a/listen/llm/{item_id}   the LLM calls one item made: prompt and
                                               raw response (plain text, untrusted)
    POST /simmer/path-a/listen/sources         add / overwrite a manual source
    POST /simmer/path-a/listen/sources/enable  switch a source on / off
    POST /simmer/path-a/listen/sources/remove  remove a source for good
    POST /simmer/path-a/listen/exclude         {ticker, excluded} — stop / resume
                                               listening to a ticker (the
                                               path_a_listen_exclude row)
    POST /simmer/path-a/listen/btc             {round_the_clock} — Bitcoin outside
                                               market hours (inside them it is always on)

Gate (``require_listen_admin``): the server admin token (``app.auth``), or a
signed-in Supabase user whose id is in ``SIMMER_ADMIN_USER_IDS``. That is the
same list Simmer's house-broker gate uses; it's read here from the config, since
``simmer_live`` is off-limits to Path A. With AUTH_ENABLED=false it's a no-op,
like every admin gate. 503 until the service is wired.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.auth import get_current_user
from app.config import get_settings
from app.path_a.listen.models import BTC, DESK, PLATFORMS, SourceRow

PREFIX = "/simmer/path-a/listen"
_ITEM_ID = re.compile(r"^[0-9a-f-]{8,64}$")

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
#: A GitHub organisation's login: letters, digits and single hyphens, at most 39.
GITHUB_ORG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,59}$")
CIK_RE = re.compile(r"^\d{1,10}$")
URL_RE = re.compile(r"^https://[^\s<>\"'`]{4,292}$")
MAX_URL = 300
#: Platforms a hand-added source may use (the tape is not a source).
SOURCE_PLATFORMS = tuple(p for p in PLATFORMS if p not in ("tape", "options", "delving", "bitcoindev",
                                                            "news", "price"))
URL_PLATFORMS = frozenset({"ir", "rss", "web"})

Getter = Callable[[Request], Any]


def admin_ids() -> set[str]:
    return {x.strip() for x in (get_settings().simmer_admin_user_ids or "").split(",")
            if x.strip()}


def is_listen_admin(user: dict) -> bool:
    if not get_settings().auth_enabled:
        return True
    if user.get("auth") == "admin":
        return True
    uid = user.get("id")
    return bool(uid) and str(uid) in admin_ids()


def require_listen_admin(user: dict = Depends(get_current_user)) -> dict:
    if not is_listen_admin(user):
        raise HTTPException(403, "Admin only")
    return user


def normalize_handle(platform: str, handle: str) -> str:
    """Validated, normalised handle for ``platform`` — or ValueError with the reason."""
    h = (handle or "").strip()
    if platform == "x":
        h = h.lstrip("@")
        if not X_HANDLE_RE.match(h):
            raise ValueError("X handle: 1–15 letters, digits or _")
        return h.lower()
    if platform == "edgar":
        if CIK_RE.match(h):
            return h.zfill(10)
        raise ValueError("EDGAR: the company's CIK (digits)")
    if platform == "github":
        # the organisation's login, or its address pasted whole
        h = re.sub(r"^https?://(www\.)?github\.com/", "", h, flags=re.I).strip("/@ ")
        if not GITHUB_ORG_RE.match(h):
            raise ValueError("GitHub: the organisation's name as in github.com/<name> "
                             "(letters, digits, hyphens)")
        return h.lower()
    if platform in URL_PLATFORMS or h.lower().startswith("http"):
        if len(h) > MAX_URL or not URL_RE.match(h):
            raise ValueError("URL: https://… up to 300 characters")
        return h
    if platform == "stocktwits":
        h = h.lstrip("$@")
        if not re.match(r"^[A-Za-z0-9_]{1,30}$", h):
            raise ValueError("StockTwits handle: letters, digits or _")
        return h.lower()
    if not NAME_RE.match(h):
        raise ValueError("name: up to 60 letters, digits, space, _ . -")
    return h


def _clean_ticker(t: str, platform: str = "") -> str:
    """A ticker, or ``*`` for a market-desk (global) source: an X account, or a
    GitHub organisation (which is a market-desk source only — the repo watch)."""
    u = (t or "").strip().upper()
    if platform == "github" and u != DESK:
        raise HTTPException(422, "a GitHub organisation is a market-desk source ('*')")
    if u == DESK:
        if platform not in ("x", "github"):
            raise HTTPException(422, "'*' (market desk) is for X accounts and GitHub "
                                     "organisations only")
        return u
    if not TICKER_RE.match(u):
        raise HTTPException(422, "bad ticker")
    if u == BTC and platform:
        raise HTTPException(422, "Bitcoin's sources are fixed: none can be added or changed")
    return u


def _clean_platform(p: str) -> str:
    p = (p or "").strip().lower()
    if p not in SOURCE_PLATFORMS:
        raise HTTPException(422, f"platform must be one of {', '.join(SOURCE_PLATFORMS)}")
    return p


def _short(v: Optional[str], cap: int) -> Optional[str]:
    if v is None:
        return None
    v = " ".join(str(v).split())
    return v[:cap] or None


class SourceIn(BaseModel):
    ticker: str = Field(max_length=10)
    platform: str = Field(max_length=20)
    handle: str = Field(max_length=MAX_URL)
    label: Optional[str] = Field(default=None, max_length=60)
    note: Optional[str] = Field(default=None, max_length=300)
    weight: float = Field(default=1.0, ge=0.0, le=5.0)


class PendingNoteIn(BaseModel):
    ticker: str = Field(max_length=10)
    text: str = Field(min_length=1, max_length=500)
    date: Optional[str] = Field(default=None, max_length=10)
    url: Optional[str] = Field(default=None, max_length=500)


class PendingRemoveIn(BaseModel):
    ticker: str = Field(max_length=10)
    id: str = Field(max_length=40)


class SourceSwitch(BaseModel):
    ticker: str = Field(max_length=10)
    platform: str = Field(max_length=20)
    handle: str = Field(max_length=MAX_URL)
    enabled: bool


class SourceRef(BaseModel):
    ticker: str = Field(max_length=10)
    platform: str = Field(max_length=20)
    handle: str = Field(max_length=MAX_URL)


def _nudge_repos(svc: Any, platform: str) -> None:
    """A GitHub source changed: the repo watch checks again shortly (else it would be
    up to half an hour before a new organisation is first looked at)."""
    fn = getattr(svc, "nudge_repos", None)
    if platform == "github" and fn is not None:
        try:
            fn()
        except Exception:                                         # noqa: BLE001
            pass


def _patch(svc: Any, ticker: str, platform: str, handle: str, **kw: Any) -> None:
    """Show a saved change on the page at once (the service's rows in memory); the
    next refresh reads the saved rows again, so a failure here costs nothing."""
    fn = getattr(svc, "patch_source", None)
    if fn is None:
        return
    try:
        fn(ticker, platform, handle, **kw)
    except Exception:                                             # noqa: BLE001
        pass


class ExcludeIn(BaseModel):
    ticker: str = Field(max_length=10)
    excluded: bool


class BtcIn(BaseModel):
    round_the_clock: bool


class PaceIn(BaseModel):
    setting: str = Field(max_length=40)
    seconds: Optional[float] = None         # None = back to the default


def _state(request: Request) -> Any:
    return getattr(request.app.state, "path_a_listen", None)


def build_router(*, get_service: Getter = _state) -> APIRouter:
    router = APIRouter()

    def svc_or_503(request: Request) -> Any:
        svc = get_service(request)
        if svc is None:
            raise HTTPException(503, "path a listeners are not running")
        return svc

    @router.get(f"{PREFIX}/access")
    async def listen_access(user: dict = Depends(get_current_user)):
        return {"admin": is_listen_admin(user)}

    @router.get(f"{PREFIX}/overview", dependencies=[Depends(require_listen_admin)])
    async def listen_overview(request: Request):
        return svc_or_503(request).snapshot()

    @router.get(f"{PREFIX}/ticker/{{symbol}}", dependencies=[Depends(require_listen_admin)])
    async def listen_ticker(request: Request, symbol: str):
        sym = _clean_ticker(symbol)
        out = await svc_or_503(request).ticker_detail(sym)
        if out is None:
            raise HTTPException(404, f"{sym} is not watched")
        return out

    @router.get(f"{PREFIX}/costs", dependencies=[Depends(require_listen_admin)])
    async def listen_costs(request: Request):
        """Each listening source: what it connects to, how often, and what it has cost
        today and since the first record. A credential is reported as set or missing —
        never its value."""
        return await svc_or_503(request).costs(get_settings())

    @router.get(f"{PREFIX}/report", dependencies=[Depends(require_listen_admin)])
    async def listen_report(request: Request, days: int = Query(default=5, ge=1, le=90)):
        return await svc_or_503(request).report(days)

    @router.get(f"{PREFIX}/llm/{{item_id}}", dependencies=[Depends(require_listen_admin)])
    async def listen_llm_calls(request: Request, item_id: str):
        iid = str(item_id or "").strip().lower()
        if not _ITEM_ID.match(iid):
            raise HTTPException(422, "bad item id")
        rows = await svc_or_503(request).llm_calls(iid)
        if rows is None:
            raise HTTPException(503, "could not read the LLM calls")
        out = []
        for r in rows:
            d = r.get("detail") if isinstance(r.get("detail"), dict) else {}
            out.append({"ts": r.get("ts"), "stage": r.get("stage"), "backend": r.get("backend"),
                        "model": r.get("model"), "prompt_version": r.get("prompt_version"),
                        "cost_usd": r.get("cost_usd"), "latency_s": r.get("latency_s"),
                        "error": r.get("error"), "prompt": d.get("prompt"),
                        "response": d.get("response")})
        return {"item_id": iid, "calls": out}

    @router.post(f"{PREFIX}/sources", dependencies=[Depends(require_listen_admin)])
    async def listen_add_source(request: Request, body: SourceIn):
        svc = svc_or_503(request)
        platform = _clean_platform(body.platform)
        ticker = _clean_ticker(body.ticker, platform)
        try:
            handle = normalize_handle(platform, body.handle)
        except ValueError as e:
            raise HTTPException(422, str(e))
        row = {"ticker": ticker, "platform": platform, "handle": handle,
               "label": _short(body.label, 60), "note": _short(body.note, 300),
               "weight": float(body.weight), "enabled": True}
        if not await svc.store.upsert_manual_source(row):
            raise HTTPException(503, "could not save the source")
        svc.request_refresh()
        _nudge_repos(svc, platform)
        # a source nothing reads is said at once, not found out later (owner, 2026-12-24)
        why = None
        fn = getattr(svc, "not_read_reason", None)
        if fn is not None:
            try:
                why = fn(SourceRow(ticker, platform, handle, origin="manual"))
            except Exception:                                     # noqa: BLE001
                why = None
        return {"ok": True, "source": {**row, "origin": "manual"}, "not_read": why}

    @router.post(f"{PREFIX}/sources/enable", dependencies=[Depends(require_listen_admin)])
    async def listen_enable_source(request: Request, body: SourceSwitch):
        svc = svc_or_503(request)
        platform = _clean_platform(body.platform)
        ticker = _clean_ticker(body.ticker, platform)
        try:
            handle = normalize_handle(platform, body.handle)
        except ValueError as e:
            raise HTTPException(422, str(e))
        # An X account with the automatic check's "no" mark, switched by hand: it is
        # the owner's from now on — its note says so, and the check never judges it
        # again, on or off (x_verify.hand_mark). That is a rejected account switched
        # on, and also one the owner had switched on before, now switched off again.
        note = None
        rows = await svc.store.sources(ticker=ticker)
        if rows is None:
            raise HTTPException(503, "could not read the source")
        row = next((s for s in rows if s.platform == platform and s.handle == handle), None)
        if row is not None and row.removed:
            # removed (say, in another tab): there is nothing to switch any more
            raise HTTPException(404, "this source was removed; add it again to use it")
        if platform == "x":
            from app.path_a.listen.x_verify import hand_mark
            if row is not None and row.origin != "manual" and row.enabled != body.enabled:
                note = hand_mark(row.note, datetime.now(timezone.utc).date())
        if note is not None:
            done = await svc.store.set_source_check(ticker, platform, handle, note=note,
                                                    enabled=body.enabled)
        else:
            done = await svc.store.set_source_enabled(ticker, platform, handle, body.enabled)
        if not done:
            raise HTTPException(503, "could not update the source")
        _patch(svc, ticker, platform, handle, enabled=body.enabled, note=note)
        svc.request_refresh()
        _nudge_repos(svc, platform)
        return {"ok": True, "enabled": body.enabled}

    @router.post(f"{PREFIX}/sources/remove", dependencies=[Depends(require_listen_admin)])
    async def listen_remove_source(request: Request, body: SourceRef):
        """Remove a source for good (owner, 2026-12-26). The row is not deleted,
        whoever added it: the automatic list adds whatever has no row, so a deleted
        source it finds would be back, switched on, at the next rebuild. It is
        switched off, marked removed and hidden; it is never listed, listened to or
        judged again. Adding it by hand brings it back."""
        svc = svc_or_503(request)
        platform = _clean_platform(body.platform)
        ticker = _clean_ticker(body.ticker, platform)
        try:
            handle = normalize_handle(platform, body.handle)
        except ValueError as e:
            raise HTTPException(422, str(e))
        rows = await svc.store.sources(ticker=ticker)
        if rows is None:
            raise HTTPException(503, "could not read the source")
        row = next((s for s in rows if s.platform == platform and s.handle == handle
                    and not s.removed), None)
        if row is None:
            raise HTTPException(404, "no such source")
        from app.path_a.listen.models import removed_mark
        done = await svc.store.mark_source_removed(
            ticker, platform, handle,
            removed_mark(row.note, datetime.now(timezone.utc).date()))
        if not done:
            raise HTTPException(503, "could not remove the source")
        _patch(svc, ticker, platform, handle, drop=True)
        svc.request_refresh()
        return {"ok": True, "removed": True}

    @router.post(f"{PREFIX}/x-recheck", dependencies=[Depends(require_listen_admin)])
    async def listen_x_recheck(request: Request, dry: bool = False):
        """Judge every X account the automatic check switched off again, now.
        ``?dry=true``: write nothing — list what a real run would switch on."""
        return await svc_or_503(request).recheck_x_now(dry=dry)

    @router.post(f"{PREFIX}/exclude", dependencies=[Depends(require_listen_admin)])
    async def listen_exclude(request: Request, body: ExcludeIn):
        svc = svc_or_503(request)
        ticker = _clean_ticker(body.ticker)
        if ticker in (DESK, BTC):             # Bitcoin has its own switch (POST /btc)
            raise HTTPException(422, "bad ticker")
        new = await svc.set_excluded(ticker, body.excluded)
        if new is None:
            raise HTTPException(503, "could not save the exclude list")
        return {"ok": True, "ticker": ticker, "excluded": body.excluded, "exclude": new}

    @router.post(f"{PREFIX}/btc", dependencies=[Depends(require_listen_admin)])
    async def listen_btc(request: Request, body: BtcIn):
        """Bitcoin outside market hours: on / off. Market hours always stay on."""
        svc = svc_or_503(request)
        if not await svc.set_btc_all_hours(body.round_the_clock):
            raise HTTPException(503, "could not save the Bitcoin switch")
        return {"ok": True, "round_the_clock": body.round_the_clock}

    @router.post(f"{PREFIX}/pace", dependencies=[Depends(require_listen_admin)])
    async def listen_pace(request: Request, body: PaceIn):
        """How often one polled source is read ("Sources & costs"). The value is kept
        in the page's own settings row; ``seconds`` null removes it (the default)."""
        from app.path_a.listen.settings import PACE_RANGES
        svc = svc_or_503(request)
        rng = PACE_RANGES.get(body.setting)
        if rng is None:
            raise HTTPException(422, "not a pace that can be changed")
        sec = body.seconds
        if sec is not None and not (sec == sec and rng[0] <= sec <= rng[1]):
            raise HTTPException(422, f"between {rng[0]:g} and {rng[1]:g} seconds")
        new = await svc.set_pace(body.setting, sec)
        if new is None:
            raise HTTPException(503, "could not save the pace")
        return {"ok": True, "setting": body.setting, "seconds": sec, "pace": new}

    # ---- what is pending for a ticker (spec §18.32, stage 1): admin only ----------
    def pending_or_503(request: Request) -> Any:
        p = getattr(getattr(svc_or_503(request), "parts", None), "pending", None)
        if p is None:
            raise HTTPException(503, "pending stories are not running")
        return p

    @router.post(f"{PREFIX}/pending/note")
    async def listen_pending_note(request: Request, body: PendingNoteIn,
                                  user: dict = Depends(require_listen_admin)):
        """Save the admin's note about a ticker. Saved at once; checked by one web
        search inside the listening hours. The note's words go to that search's model
        and to nobody else; no customer route returns them."""
        p = pending_or_503(request)
        ticker = _clean_ticker(body.ticker)
        if ticker == DESK:
            raise HTTPException(422, "bad ticker")
        row, why = await p.add_note(ticker, body.text, body.date, body.url,
                                    written_by=str(user.get("id") or user.get("auth") or ""))
        if row is None:
            from app.path_a.listen.pending import STORE_FAULTS
            # the storage's fault is a 503; a note that cannot be stored is a 422
            raise HTTPException(503 if why in STORE_FAULTS else 422,
                                why or "the note could not be saved")
        return {"ok": True, "pending": p.view(ticker)}

    @router.post(f"{PREFIX}/pending/remove", dependencies=[Depends(require_listen_admin)])
    async def listen_pending_remove(request: Request, body: PendingRemoveIn):
        p = pending_or_503(request)
        ticker = _clean_ticker(body.ticker)
        rid = str(body.id or "").strip().lower()
        if not _ITEM_ID.match(rid):
            raise HTTPException(422, "bad id")
        row = getattr(p, "rows", {}).get(rid)
        if row is None or row.get("ticker") != ticker:
            raise HTTPException(404, "no such pending story")
        if not await p.remove(rid):
            raise HTTPException(503, "could not remove it")
        return {"ok": True, "pending": p.view(ticker)}

    return router


#: Mounted next to the Path A router in main.mount_routers. It also carries the
#: user-facing News tab route (public_api, any Simmer user — spec §18.15).
router = build_router()
from app.path_a.listen import public_api as _public_api  # noqa: E402

router.include_router(_public_api.router)
