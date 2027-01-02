"""The email of an alert (owner, 2027-01-01): every alert written for a user is mailed to them
when "Email my alerts" is on in their settings (``simmer_settings.notify_email``) and the box
for its kind is ticked (``prefs.email``; one never touched counts as ticked): watch-list
tickers (an admin's test trades too), overnight movers, Bitcoin and crypto. One place for all of them: whoever writes a
row into ``simmer_alerts`` calls ``mail_soon(row)`` once the row is new.

Sent in a task of its own, tried again when it fails; the alert is on the page either way.
What waits lives in memory: a restart within those minutes loses the email, not the alert.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from . import emailer, simmer_email, supabase_admin
from .config import get_settings

log = logging.getLogger("edgelane.alert_mail")

KINDS = ("watchlist", "overnight", "crypto")
AGAIN_S = (60.0, 300.0)                       # waits before the second and the third try
_tasks: set[asyncio.Task] = set()
_faults: dict[str, str] = {}                  # user → why their last email did not go out
_sleep = asyncio.sleep


def fault_of(user_id: str) -> Optional[str]:
    """Why this user's last alert email did not go out (None = nothing wrong)."""
    return _faults.get(str(user_id))


def kind_of(row: dict) -> str:
    if row.get("state") == "bitcoin":
        return "crypto"
    if row.get("state") == "overnight" or (row.get("payload") or {}).get("path") == "overnight":
        return "overnight"                    # its exit as well
    return "watchlist"


def wanted(settings: dict, kind: str) -> bool:
    """Does a user with these settings want this kind of alert by email?"""
    boxes = (settings.get("prefs") or {}).get("email") or {}
    return bool(settings.get("notify_email")) and boxes.get(kind) is not False


async def mail_alert(row: dict) -> tuple[str, str]:
    """One try → (``sent`` | ``off`` = the user does not want it | ``failed`` = try again |
    ``unknown`` = handed over, no answer: it may have arrived, not sent twice; why).
    Never raises."""
    uid = str(row.get("user_id") or "")
    try:
        got = await supabase_admin.select_many(
            "simmer_settings", "notify_email,prefs", {"user_id": f"eq.{uid}"}, limit=1)
        if got is None:
            return "failed", "your email setting could not be read"
        if not got or not wanted(got[0], kind_of(row)):
            return "off", ""
        to = await supabase_admin.get_user_email(uid)
        if not to:
            return "failed", "your email address could not be read"
        cfg = get_settings()
        subject, html = simmer_email.render_alert_email(row, app_url=cfg.simmer_app_url)
        ok = await emailer.send_email(to, subject, html, from_email=cfg.simmer_alert_from_email)
        if ok:
            log.info("[alert-email] sent %s %s to %s", row.get("symbol"), row.get("state"), uid)
            return "sent", ""
        return ("unknown", "the mail service did not answer, so it may not have arrived") if ok is None \
            else ("failed", "the mail service did not take it")
    except Exception as e:                                        # noqa: BLE001
        log.exception("[alert-email] failed for user %s", uid)
        return "failed", f"an error ({type(e).__name__})"


async def _deliver(row: dict) -> None:
    uid = str(row.get("user_id") or "")
    for wait in (*AGAIN_S, None):
        how, why = await mail_alert(row)
        if how == "sent":
            _faults.pop(uid, None)
        if how in ("sent", "off"):
            return
        _faults[uid] = why
        log.warning("[alert-email] %s %s for user %s: %s", row.get("symbol"), row.get("state"), uid, why)
        if how == "unknown":
            return
        if wait is not None:
            await _sleep(wait)


async def _if_written(row: dict) -> None:
    for wait in AGAIN_S:
        await _sleep(wait)
        got = await supabase_admin.select_many("simmer_alerts", "id", {"id": f"eq.{row['id']}"}, limit=1)
        if got is not None:
            if got:
                await _deliver(row)
            return
    _faults[str(row.get("user_id") or "")] = "whether the alert was written could not be looked up"
    log.warning("[alert-email] %s: whether the alert was written could not be looked up", row.get("symbol"))


def _start(work: Any) -> None:
    try:
        t = asyncio.get_running_loop().create_task(work, name="edgelane.alert_mail")
    except Exception as e:                                        # noqa: BLE001
        work.close()
        log.warning("[alert-email] could not be started (%s)", type(e).__name__)
        return
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


def mail_soon(row: dict) -> None:
    """Mail a NEW alert row without holding up whoever wrote it. Never raises."""
    _start(_deliver({"created_at": datetime.now(timezone.utc).isoformat(), **row}))


def mail_if_written(row: dict) -> None:
    """The write gave no answer. ``row`` carries its own ``id``: if it is there after all, it
    is mailed (whoever writes it again finds it there and mails nothing)."""
    _start(_if_written({"created_at": datetime.now(timezone.utc).isoformat(), **row}))


async def drain() -> None:
    """Wait for the emails being sent (tests)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)
