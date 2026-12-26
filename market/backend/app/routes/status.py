"""Service health + market-hours status."""
from __future__ import annotations
from datetime import datetime
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Request

from .. import level_view
from ..poller import state as poller_state
from ..tradier_client import get_rate_limit_state

router = APIRouter()


def _is_market_open(tz_name: str, open_hhmm: str, close_hhmm: str) -> tuple[bool, str]:
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    if now.weekday() >= 5:
        return False, f"weekend ({now.strftime('%A')})"
    open_h, open_m = (int(x) for x in open_hhmm.split(":"))
    close_h, close_m = (int(x) for x in close_hhmm.split(":"))
    open_dt = now.replace(hour=open_h, minute=open_m, second=0, microsecond=0)
    close_dt = now.replace(hour=close_h, minute=close_m, second=0, microsecond=0)
    if now < open_dt:
        mins = int((open_dt - now).total_seconds() / 60)
        return False, f"market opens in {mins}m"
    if now >= close_dt:
        return False, "market closed for the day"
    return True, "market open"


def _latest_poll_ts() -> str | None:
    if not poller_state.last_poll_at:
        return None
    return max(poller_state.last_poll_at.values())


def _latest_poll_symbol() -> str | None:
    if not poller_state.last_poll_at:
        return None
    return max(poller_state.last_poll_at.items(), key=lambda kv: kv[1])[0]


def _simmer_lease():
    from .. import role, simmer_runner
    return simmer_runner.public_status() if role.runs_simmer(role.current()) else None


@router.get("/status")
async def status(request: Request):
    s = request.app.state.settings
    is_open, reason = _is_market_open(s.market_hours_tz, s.market_open, s.market_close)
    if poller_state.is_polling and poller_state.last_loop_at:
        # the poller's gate is the real one (Tradier calendar: holidays, half days)
        is_open, reason = bool(poller_state.market_open), poller_state.market_reason or reason
    using_mock = bool(getattr(request.app.state, "using_mock", False))
    rl = get_rate_limit_state() or None
    # NOTE: the house Tradier account number is deliberately NOT exposed here.
    # /status is public and the house connection is read-only for regular users;
    # leaking the account id let the market UI prefill it into the order ticket
    # ("implicit admin config"). Orders now resolve the account from each user's
    # own broker connection (see routes/orders.py:_resolve_broker).
    return {
        "alive": True,
        "version": "0.1.0",
        "market_open": is_open,
        "market_reason": reason,
        # The Matrix symbol dropdown reads this; levels mode = SPX only (§3.4).
        "symbols": level_view.level_symbols(s, s.symbols),
        "poll_interval_sec": s.poll_interval_sec,
        "tradier_env": s.tradier_env,
        "using_mock": using_mock,
        "tradier_mode": s.tradier_mode,
        "tradier_rate_limit": rl,
        "tradier_last_auth_at": poller_state.last_tradier_success_at,
        "tradier_last_error": poller_state.last_tradier_error,
        "tradier_last_error_at": poller_state.last_tradier_error_at,
        "polling": poller_state.is_polling,
        # Simmer single-runner lease (migration 0054) when this process runs
        # Simmer: held | standby, missing_table = 0054 not applied. No host names.
        "simmer_lease": _simmer_lease(),
        "poller_market_open": poller_state.market_open,
        "poller_market_reason": poller_state.market_reason,
        # Off-hours polling policy — the UI mirrors this so it doesn't hammer
        # /status + /snapshot every 5s for data the poller isn't refreshing.
        #   poll_when_closed  → mock/dev/forced: full cadence regardless of clock
        #   display_when_closed → live: one slow display-only poll, no persistence
        # Neither → fully idle off-hours.
        "poll_when_closed": bool(s.should_poll_when_market_closed),
        "display_when_closed": bool(s.display_when_closed),
        "closed_display_interval_sec": int(s.closed_display_interval_sec),
        # levels mode with the level engine off: nothing is fetched; the UI stops
        # asking for /snapshot + /accuracy (each costs a database access check)
        "level_engine_off": poller_state.engine_off,
        "evaluation_active": poller_state.evaluation_active,
        "last_poll_at": poller_state.last_poll_at,
        "last_loop_at": poller_state.last_loop_at,
        "last_error": poller_state.last_error,
        "last_poll_ts": _latest_poll_ts(),
        "last_poll_symbol": _latest_poll_symbol(),
    }
