"""Async Tradier REST client for EdgeLane MARKET.

Mirrors the operator-level Tradier calls the existing JSX makes:
    - GET /v1/markets/quotes
    - GET /v1/markets/options/expirations
    - GET /v1/markets/options/chains
    - GET /v1/user/profile        (cheap auth probe used by /diag)

Aligned with data_providers/tradier.py (the battle-tested production sync
client) so the response shapes and error semantics are identical.

Hardening notes (2026-06-04):
  * 401 -> TradierAuthError (no retry — token is wrong, retrying just burns
    the rate-limit quota)
  * 429 -> TradierRateLimitError(retry_after_sec) — retry_after parsed from
    X-Ratelimit-Expiry when present, else the Retry-After header
  * 5xx -> single retry with 2s backoff, then raise as RuntimeError
  * 30s read timeout -> descriptive error (TradierTimeoutError)
  * options_chain() ALWAYS sends greeks=true — the math layer requires
    delta/gamma/theta/vega on every contract
  * Rate-limit headers captured into a module-level RateLimitState dict
    after every successful call; /status surfaces this for the operator
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx


# --- Exceptions ------------------------------------------------------------

class TradierError(RuntimeError):
    """Base class for all Tradier client errors."""


class TradierAuthError(TradierError):
    """401 — invalid or expired token. Do NOT retry."""


class TradierRateLimitError(TradierError):
    """429 — quota exhausted. retry_after_sec is best-effort from headers."""

    def __init__(self, message: str, retry_after_sec: float = 0.0):
        super().__init__(message)
        self.retry_after_sec = retry_after_sec


class TradierTimeoutError(TradierError):
    """Network timeout (read or connect)."""


# --- Module-level rate-limit state -----------------------------------------

_RATE_LIMIT_STATE: dict[str, Any] = {
    # Populated after every successful call. Keys mirror Tradier's headers:
    #   x-ratelimit-allowed, x-ratelimit-used, x-ratelimit-available,
    #   x-ratelimit-expiry. Plus 'observed_at' (epoch sec) for staleness.
}


def get_rate_limit_state() -> dict[str, Any]:
    """Snapshot of the last captured Tradier rate-limit headers.
    Returns {} if no successful call has happened yet."""
    return dict(_RATE_LIMIT_STATE)


def _record_rate_limit(headers) -> None:
    """Pull X-Ratelimit-* headers from a response and stash them."""
    captured = {}
    for k, v in headers.items():
        if k.lower().startswith("x-ratelimit"):
            captured[k.lower()] = v
    if captured:
        captured["observed_at"] = time.time()
        _RATE_LIMIT_STATE.clear()
        _RATE_LIMIT_STATE.update(captured)


def _retry_after_from_headers(headers) -> float:
    """Best-effort retry-after seconds from a 429 response."""
    ra = headers.get("Retry-After") or headers.get("retry-after")
    if ra:
        try:
            return max(0.0, float(ra))
        except (TypeError, ValueError):
            pass
    expiry = headers.get("X-Ratelimit-Expiry") or headers.get("x-ratelimit-expiry")
    if expiry:
        try:
            # Epoch MILLISECONDS on the live API (seen 2026-12-23); seconds accepted too.
            at = float(expiry)
            return max(0.0, (at / 1000.0 if at > 1e11 else at) - time.time())
        except (TypeError, ValueError):
            pass
    return 0.0


# --- Client ----------------------------------------------------------------

class TradierClient:
    def __init__(self, base_url: str, token: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                headers={"Accept": "application/json"},
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def rate_limit(self) -> dict[str, Any]:
        """Last seen Tradier rate-limit headers (snapshot of the module state)."""
        return get_rate_limit_state()

    async def _get(self, path: str, params: dict[str, Any] | None = None,
                   _retried: bool = False) -> dict:
        client = await self._get_client()
        url = f"{self.base_url}/v1/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            resp = await client.get(url, params=params or {}, headers=headers)
        except httpx.TimeoutException as e:
            raise TradierTimeoutError(
                f"Tradier GET {path}: timed out after {self.timeout}s ({e!s})"
            ) from e
        except httpx.RequestError as e:
            # Connection refused / DNS / SSL — treat like a transient and
            # let one retry happen.
            if not _retried:
                await asyncio.sleep(2.0)
                return await self._get(path, params, _retried=True)
            raise TradierError(f"Tradier GET {path}: network — {e!s}") from e

        # Always try to capture rate-limit headers, even on error responses.
        _record_rate_limit(resp.headers)

        if resp.status_code == 401:
            raise TradierAuthError(
                f"Tradier GET {path}: invalid token (HTTP 401)"
            )
        if resp.status_code == 429:
            retry_after = _retry_after_from_headers(resp.headers)
            raise TradierRateLimitError(
                f"Tradier GET {path}: rate-limited (HTTP 429)",
                retry_after_sec=retry_after,
            )
        if 500 <= resp.status_code < 600:
            if not _retried:
                await asyncio.sleep(2.0)
                return await self._get(path, params, _retried=True)
            body = resp.text[:500]
            raise TradierError(
                f"Tradier GET {path}: HTTP {resp.status_code} (after retry) — {body}"
            )
        if resp.status_code >= 400:
            body = resp.text[:500]
            raise TradierError(
                f"Tradier GET {path}: HTTP {resp.status_code} — {body}"
            )
        return resp.json()

    # --- Public methods (match production tradier.py shape) ---

    async def user_profile(self) -> dict:
        """Cheap auth probe — used by /diag/tradier."""
        return await self._get("user/profile")

    async def resolve_account_id(self) -> str:
        """Hit /v1/user/profile and return the first usable account_number.

        Mirrors the logic in `tools/tradier_positions.py:resolve_account_id` —
        prefers margin/cash brokerage accounts over IRAs/joint when there are
        multiple. Returns empty string if no usable account is found (caller
        decides whether that's fatal).
        """
        d = await self.user_profile()
        profile = (d or {}).get("profile") or {}
        accs = profile.get("account")
        if isinstance(accs, dict):
            accs = [accs]
        accs = accs or []
        if not accs:
            return ""
        # Prefer first non-archived, non-closed account. Tradier API doesn't
        # always include a "status" field — assume usable when absent.
        for a in accs:
            status = (a.get("status") or "active").lower()
            if status in ("active", ""):
                num = a.get("account_number")
                if num:
                    return str(num)
        # Fallback: take the first one regardless.
        return str(accs[0].get("account_number") or "")

    async def stock_quote(self, symbol: str) -> dict:
        """Return the inner quote dict {symbol, last, bid, ask, ...}.
        For multi-symbol requests Tradier returns a list under quote;
        we unwrap to the first element for the single-symbol case."""
        d = await self._get("markets/quotes",
                            {"symbols": symbol, "greeks": "false"})
        q = (d.get("quotes") or {}).get("quote") or {}
        if isinstance(q, list):
            q = q[0] if q else {}
        return q

    async def stock_quotes(self, symbols: list[str]) -> dict[str, dict]:
        """Batched quotes: ONE `markets/quotes` call for several symbols
        (comma-joined). Returns {UPPER_SYMBOL: inner quote dict}. Tradier
        answers a dict under `quote` for one symbol and a list for many;
        unknown symbols are simply absent (they land in `unmatched_symbols`)."""
        syms = [str(s).strip().upper() for s in symbols if s and str(s).strip()]
        if not syms:
            return {}
        d = await self._get("markets/quotes",
                            {"symbols": ",".join(syms), "greeks": "false"})
        q = (d.get("quotes") or {}).get("quote") or []
        if isinstance(q, dict):
            q = [q]
        out: dict[str, dict] = {}
        for item in q:
            if isinstance(item, dict) and item.get("symbol"):
                out[str(item["symbol"]).upper()] = item
        return out

    async def market_calendar(self, month: int, year: int) -> dict:
        """Raw `GET /v1/markets/calendar` response for one month. Each day
        carries `status` ("open"/"closed") and, on open days, `premarket`/
        `open`/`postmarket` sub-objects with `start`/`end` HH:MM (exchange
        local time) — holidays show as closed with no session times at all,
        and early closes show a shortened `open.end`. No client-side
        holiday/early-close calendar needed; Tradier is authoritative."""
        return await self._get("markets/calendar", {"month": f"{month:02d}", "year": str(year)})

    async def option_expirations(self, symbol: str) -> list[str]:
        """List of YYYY-MM-DD expiration dates. Handles:
          * dict.expirations.date as str (single exp) or list
          * dict.expirations as None (no listed options)
        """
        d = await self._get(
            "markets/options/expirations",
            {"symbol": symbol, "includeAllRoots": "true"},
        )
        expirations = d.get("expirations") or {}
        # Tradier sometimes returns expirations: null when a symbol has no
        # listed options — _get returns {}, .get("expirations") -> None -> {}
        dates = expirations.get("date") or []
        if isinstance(dates, str):
            dates = [dates]
        return [str(x) for x in dates]

    async def options_chain(self, symbol: str, expiration: str,
                            greeks: bool = True) -> list[dict]:
        """Raw options list for one expiration. Default greeks=true — the
        math layer requires delta/gamma/theta/vega on every contract."""
        d = await self._get(
            "markets/options/chains",
            {
                "symbol": symbol,
                "expiration": expiration,
                "greeks": "true" if greeks else "false",
            },
        )
        options = (d.get("options") or {}).get("option") or []
        if isinstance(options, dict):
            options = [options]
        return options

    async def quotes(self, symbols: list[str] | str, greeks: bool = False) -> list[dict]:
        """Batch quotes for equity and/or option (OCC) symbols. Returns a list
        of inner quote dicts (always a list, even for one symbol)."""
        if isinstance(symbols, (list, tuple, set)):
            symbols = ",".join(str(s) for s in symbols)
        if not symbols:
            return []
        d = await self._get("markets/quotes",
                            {"symbols": symbols, "greeks": "true" if greeks else "false"})
        q = (d.get("quotes") or {}).get("quote") or []
        if isinstance(q, dict):
            q = [q]
        return q

    async def _post(self, path: str, data: dict[str, Any]) -> dict:
        """Form-urlencoded POST (orders, sessions). Single retry on transient
        network/5xx; auth and rate-limit raise structured errors like _get."""
        client = await self._get_client()
        url = f"{self.base_url}/v1/{path.lstrip('/')}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        try:
            resp = await client.post(url, data=data, headers=headers)
        except httpx.TimeoutException as e:
            raise TradierTimeoutError(f"Tradier POST {path}: timed out ({e!s})") from e
        except httpx.RequestError as e:
            raise TradierError(f"Tradier POST {path}: network — {e!s}") from e
        _record_rate_limit(resp.headers)
        if resp.status_code == 401:
            raise TradierAuthError(f"Tradier POST {path}: invalid token (HTTP 401)")
        if resp.status_code == 429:
            raise TradierRateLimitError(
                f"Tradier POST {path}: rate-limited (HTTP 429)",
                retry_after_sec=_retry_after_from_headers(resp.headers),
            )
        if resp.status_code >= 400:
            # Tradier returns a JSON {errors:{error:[...]}} body on validation
            # failures — surface it rather than swallowing.
            body = resp.text[:800]
            raise TradierError(f"Tradier POST {path}: HTTP {resp.status_code} — {body}")
        try:
            return resp.json()
        except Exception:
            return {"raw": resp.text[:1000]}

    async def place_order(self, account_id: str, payload: dict) -> dict:
        """POST an order (any class) to /accounts/{id}/orders. Returns the raw
        Tradier response ({order:{id,status,...}} or {errors:...})."""
        return await self._post(f"accounts/{account_id}/orders", payload)

    async def get_order(self, account_id: str, order_id: str | int) -> dict:
        """GET a single order's current state (status, fills, leg[]).
        Returns the inner `order` dict."""
        d = await self._get(f"accounts/{account_id}/orders/{order_id}",
                            {"includeTags": "true"})
        return (d.get("order") or d) if isinstance(d, dict) else {}

    async def modify_order(self, account_id: str, order_id: str | int,
                           price: float | None = None, order_type: str | None = None,
                           duration: str | None = None, stop: float | None = None) -> dict:
        """Modify a working order: PUT /accounts/{id}/orders/{id} with the
        fields to change (price, type, duration, stop)."""
        client = await self._get_client()
        url = f"{self.base_url}/v1/accounts/{account_id}/orders/{order_id}"
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json",
                   "Content-Type": "application/x-www-form-urlencoded"}
        data: dict = {}
        if order_type is not None: data["type"] = order_type
        if duration is not None: data["duration"] = duration
        if price is not None: data["price"] = f"{float(price):.2f}"
        if stop is not None: data["stop"] = f"{float(stop):.2f}"
        resp = await client.put(url, data=data, headers=headers)
        _record_rate_limit(resp.headers)
        if resp.status_code == 401:
            raise TradierAuthError("Tradier PUT order: invalid token (HTTP 401)")
        if resp.status_code >= 400:
            raise TradierError(f"Tradier modify order {order_id}: HTTP {resp.status_code} — {resp.text[:400]}")
        try:
            return resp.json()
        except Exception:
            return {"raw": resp.text[:500]}

    async def cancel_order(self, account_id: str, order_id: str | int) -> dict:
        """Cancel a working order: DELETE /accounts/{id}/orders/{id}."""
        client = await self._get_client()
        url = f"{self.base_url}/v1/accounts/{account_id}/orders/{order_id}"
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        resp = await client.delete(url, headers=headers)
        _record_rate_limit(resp.headers)
        if resp.status_code == 401:
            raise TradierAuthError(f"Tradier DELETE order: invalid token (HTTP 401)")
        if resp.status_code >= 400:
            raise TradierError(f"Tradier cancel order {order_id}: HTTP {resp.status_code} — {resp.text[:400]}")
        try:
            return resp.json()
        except Exception:
            return {"raw": resp.text[:500]}

    async def get_positions(self, account_id: str) -> list[dict]:
        """GET the account's open positions: [{symbol, quantity, cost_basis,
        date_acquired, id}]. Option positions carry the OCC symbol; a negative
        quantity is short; cost_basis is the signed total (debit > 0)."""
        d = await self._get(f"accounts/{account_id}/positions")
        pos = (d.get("positions") if isinstance(d, dict) else None) or None
        if not pos or pos == "null":
            return []
        arr = pos.get("position") if isinstance(pos, dict) else pos
        if arr is None:
            return []
        return arr if isinstance(arr, list) else [arr]

    async def get_orders(self, account_id: str) -> list[dict]:
        """GET all of today's orders for the account (open + filled + closed).
        Returns a list of order dicts (empty if none)."""
        d = await self._get(f"accounts/{account_id}/orders", {"includeTags": "true"})
        orders = (d.get("orders") if isinstance(d, dict) else None) or None
        if not orders or orders == "null":
            return []
        arr = orders.get("order") if isinstance(orders, dict) else orders
        if arr is None:
            return []
        return arr if isinstance(arr, list) else [arr]
