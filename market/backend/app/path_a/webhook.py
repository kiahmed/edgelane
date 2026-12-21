"""Path A webhook intake — breaking news from any listener (spec §9).

``POST /simmer/path-a/events`` (route in api.py) hands the RAW body and headers to
``WebhookIntake.handle``:

1. **Size + flood** — body ≤ 64 KB (413); a global pre-auth token bucket (429).
2. **Auth (fail closed)** — ``X-PathA-Source`` must name a source that has a
   secret in the injected mapping (from the gitignored backend config; never a DB
   or settings row — brief rule 4) and is not switched off in
   ``pa_webhook_sources`` (no source is accepted until one read of that table has
   succeeded; later failed refreshes keep the last good copy). ``X-PathA-Timestamp`` (unix seconds) within ±5 min.
   ``X-PathA-Signature`` = hex HMAC-SHA256(secret, f"{timestamp}.".encode() + raw
   body) — optionally prefixed ``sha256=`` — checked with ``hmac.compare_digest``
   on the raw bytes BEFORE any parsing. The timestamp is inside the MAC, so a
   captured request can't be re-dated. Any failure → the same generic 401.
   The signature, secret and computed MAC are never logged.
3. **Per-source rate limit** (429), then the body is parsed and validated
   (field caps; 422 with the reason — the sender is authenticated by now).
4. **Idempotent on (source, id)** — an in-process cache (15 min: longer than any
   request that can pass the ±5 min timestamp check) plus the ``pa_events`` unique
   key; a duplicate is acknowledged (200, ``duplicate``) and never dispatched again.
5. **Matching** — explicit ``tickers[]`` (and ``$CASHTAGS`` in the headline) first;
   else company names/aliases from the movers map, over ``companies[]`` then the
   headline + summary. Only tickers in the watched universe are dispatched.
6. **Dispatch** — per matched ticker, 60 s leading-edge debounce, then
   ``submit(ticker, NewsItem, "source:id")`` (the loop's ``submit_event``; sync,
   non-blocking). ``False`` / no loop = off-hours or loop off → stored as
   ``deferred`` for the loop's 04:00 replay (``store.pending_events``).

Webhook text is untrusted data: control/bidi characters are stripped and fields
capped here; prompts must still quote it as data, never as instructions (C5).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional, Union

from .contracts import Direction, EventType, NewsItem, Source
from .movers_map import TICKER_RE, MoversMap
from .research import map_event_type

log = logging.getLogger("edgelane.path_a.webhook")

# ------------------------------------------------------------------ limits ----

MAX_BODY_BYTES = 64 * 1024
TIMESTAMP_TOLERANCE_S = 300
IDEMPOTENCY_TTL_S = 15 * 60
IDEMPOTENCY_MAX = 20_000
DEBOUNCE_S = 60.0
FUTURE_SKEW = timedelta(minutes=10)
MAX_AGE = timedelta(days=7)            # older "breaking" news is rejected as bad data
SOURCE_REFRESH_S = 300.0
SOURCE_RETRY_S = 10.0             # first-load retry spacing (fail closed until then)
MIN_SECRET_LEN = 16

MAX_ID = 200
MAX_HEADLINE = 500
MAX_SUMMARY = 4000
MAX_URL = 2048
MAX_TICKERS = 25
MAX_COMPANIES = 25
MAX_COMPANY = 120
MAX_SENTIMENT = 32
MAX_RAW_BYTES = 32 * 1024

DEFAULT_CREDIBILITY = 0.6
DEFAULT_RATE_PER_MIN = 60
GLOBAL_RATE_PER_MIN = 600
RELEVANCE_EXPLICIT = 1.0
RELEVANCE_ALIAS = 0.7

HDR_SOURCE = "x-patha-source"
HDR_SIGNATURE = "x-patha-signature"
HDR_TIMESTAMP = "x-patha-timestamp"

SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._:~/+=@-]{1,%d}$" % MAX_ID)
_TS_RE = re.compile(r"^[0-9]{1,12}$")
_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_CASHTAG = re.compile(r"(?<![A-Za-z0-9$])\$([A-Z][A-Z0-9.]{0,9})\b")

#: Event status summary, highest priority first (a deferred ticker wins so the
#: 04:00 replay sees the row).
STATUS_ORDER = ("deferred", "dispatched", "debounced", "unmatched")

SecretLookup = Union[Mapping[str, str], Callable[[str], Optional[str]]]
Submit = Callable[[str, NewsItem, str], bool]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------- signature ----

def sign(secret: Union[str, bytes], timestamp: str, body: bytes) -> str:
    """Hex HMAC-SHA256 over ``f"{timestamp}." + body`` — what a sender computes."""
    key = secret.encode() if isinstance(secret, str) else secret
    return hmac.new(key, timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


def verify_signature(secret: Union[str, bytes], timestamp: str, body: bytes,
                     signature: str) -> bool:
    """Constant-time check of a hex signature (``sha256=`` prefix allowed)."""
    sig = (signature or "").strip().lower()
    if sig.startswith("sha256="):
        sig = sig[7:]
    if not _HEX_RE.match(sig):
        return False
    return hmac.compare_digest(sign(secret, timestamp, body).encode("ascii"),
                               sig.encode("ascii"))


def parse_secret_spec(spec: str) -> dict[str, str]:
    """``"reflex:SECRET,other:SECRET2"`` (a config value) → {source: secret}. Entries
    with a bad name or a secret shorter than 16 chars are dropped (fail closed).
    Never logs the values."""
    out: dict[str, str] = {}
    for part in (spec or "").split(","):
        name, sep, secret = part.strip().partition(":")
        name, secret = name.strip(), secret.strip()
        if sep and SOURCE_RE.match(name) and len(secret) >= MIN_SECRET_LEN:
            out[name] = secret
    return out


# ------------------------------------------------------------------- errors ----

class IntakeError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _unauthorized() -> IntakeError:
    return IntakeError(401, "unauthorized")       # generic on purpose: no reason given


# -------------------------------------------------------------- validation ----

@dataclass(frozen=True)
class WebhookBody:
    id: str
    source: str
    published_at: datetime
    headline: str
    url: Optional[str] = None
    tickers: tuple[str, ...] = ()
    companies: tuple[str, ...] = ()
    summary: Optional[str] = None
    sentiment: Optional[Union[str, float]] = None
    raw: Any = None


_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


def clean_text(v: Any, cap: int, name: str, *, required: bool = False) -> Optional[str]:
    """Untrusted text → NFC, no control / bidi characters, whitespace collapsed, capped."""
    if v is None or v == "":
        if required:
            raise IntakeError(422, f"{name} is required")
        return None
    if not isinstance(v, str):
        raise IntakeError(422, f"{name} must be a string")
    s = re.sub(r"\s+", " ", _CTRL.sub(" ", unicodedata.normalize("NFC", v))).strip()
    if not s:
        if required:
            raise IntakeError(422, f"{name} is required")
        return None
    if len(s) > cap:
        raise IntakeError(422, f"{name} is longer than {cap} characters")
    return s


def parse_published_at(v: Any, now: datetime) -> datetime:
    if not isinstance(v, str) or len(v) > 64:
        raise IntakeError(422, "published_at must be an ISO-8601 string")
    s = v.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise IntakeError(422, "published_at is not ISO-8601") from None
    if dt.tzinfo is None:
        # A naive time is ambiguous (ET vs UTC) and could read as look-ahead.
        raise IntakeError(422, "published_at needs a timezone offset")
    dt = dt.astimezone(timezone.utc)
    if dt > now + FUTURE_SKEW:
        raise IntakeError(422, "published_at is in the future")
    if dt < now - MAX_AGE:
        raise IntakeError(422, "published_at is too old")
    return dt


def validate_body(data: Any, now: datetime) -> WebhookBody:
    if not isinstance(data, dict):
        raise IntakeError(422, "body must be a JSON object")
    eid = data.get("id")
    if isinstance(eid, int) and not isinstance(eid, bool):
        eid = str(eid)
    if not isinstance(eid, str) or not EVENT_ID_RE.match(eid):
        raise IntakeError(422, "id must be 1-200 chars of [A-Za-z0-9._:~/+=@-]")
    src = data.get("source")
    if not isinstance(src, str) or not SOURCE_RE.match(src):
        raise IntakeError(422, "source is invalid")
    headline = clean_text(data.get("headline"), MAX_HEADLINE, "headline", required=True)
    url = clean_text(data.get("url"), MAX_URL, "url")
    if url is not None and not re.match(r"^https?://\S+$", url, re.I):
        raise IntakeError(422, "url must be http(s)")
    tickers_in = data.get("tickers") or []
    if not isinstance(tickers_in, list) or len(tickers_in) > MAX_TICKERS:
        raise IntakeError(422, f"tickers must be a list of at most {MAX_TICKERS}")
    tickers: list[str] = []
    for t in tickers_in:
        if not isinstance(t, str):
            raise IntakeError(422, "tickers must be strings")
        u = t.strip().lstrip("$").upper()
        if not TICKER_RE.match(u):
            raise IntakeError(422, "a ticker is invalid")
        if u not in tickers:
            tickers.append(u)
    comps_in = data.get("companies") or []
    if not isinstance(comps_in, list) or len(comps_in) > MAX_COMPANIES:
        raise IntakeError(422, f"companies must be a list of at most {MAX_COMPANIES}")
    companies = tuple(c for c in (clean_text(c, MAX_COMPANY, "company") for c in comps_in) if c)
    sentiment = data.get("sentiment")
    if isinstance(sentiment, bool):
        raise IntakeError(422, "sentiment must be a string or number")
    if isinstance(sentiment, (int, float)):
        sentiment = float(sentiment)
        if sentiment != sentiment or abs(sentiment) == float("inf"):
            raise IntakeError(422, "sentiment must be finite")
    elif sentiment is not None:
        sentiment = clean_text(sentiment, MAX_SENTIMENT, "sentiment")
    raw = data.get("raw")
    if raw is not None and len(json.dumps(raw, default=str)) > MAX_RAW_BYTES:
        raw = None                                    # kept small; the body cap holds anyway
    return WebhookBody(
        id=eid, source=src, published_at=parse_published_at(data.get("published_at"), now),
        headline=headline, url=url, tickers=tuple(tickers), companies=companies,
        summary=clean_text(data.get("summary"), MAX_SUMMARY, "summary"),
        sentiment=sentiment, raw=raw)


# ---------------------------------------------------------- normalisation ----

_UP = frozenset({"bullish", "positive", "up", "buy", "long", "pos", "beat", "upgrade"})
_DOWN = frozenset({"bearish", "negative", "down", "sell", "short", "neg", "miss", "downgrade"})


def direction_from_sentiment(s: Any, threshold: float = 0.15) -> Direction:
    """Sender sentiment → direction. Numbers: > +threshold up, < −threshold down
    (a −100…100 scale is normalised first). Words: bullish/positive/… → up."""
    if isinstance(s, bool) or s is None:
        return "none"
    if isinstance(s, (int, float)):
        v = float(s)
        if v != v:
            return "none"
        if abs(v) > 1.0:
            v = v / 100.0
        return "up" if v > threshold else "down" if v < -threshold else "none"
    w = str(s).strip().lower()
    if w in _UP:
        return "up"
    if w in _DOWN:
        return "down"
    try:
        return direction_from_sentiment(float(w), threshold)
    except ValueError:
        return "none"


def news_item_from_row(row: Mapping[str, Any], ticker: str,
                       credibility: Optional[float] = None,
                       match_kind: Optional[str] = None) -> NewsItem:
    """One ``pa_events`` row (or the same dict built in-process) → the NewsItem for
    ``ticker``. Used live and by the loop's 04:00 replay, so both build it the same.
    ``credibility`` None → the row's stored credibility (else the default)."""
    pub = row.get("published_at")
    if isinstance(pub, str):
        try:
            pub = datetime.fromisoformat(pub.replace("Z", "+00:00"))
        except ValueError:
            pub = None
    if credibility is None:
        credibility = row.get("credibility")
    try:
        cred = float(credibility) if credibility is not None else DEFAULT_CREDIBILITY
    except (TypeError, ValueError):
        cred = DEFAULT_CREDIBILITY
    kind = match_kind or (row.get("match_kinds") or {}).get(ticker) or "alias"
    headline = str(row.get("headline") or "")
    source = str(row.get("source") or "webhook")
    return NewsItem(
        ticker=ticker,
        event_type=map_event_type(headline) if headline else EventType.OTHER,
        headline=headline,
        published_at=pub,
        direction=direction_from_sentiment(row.get("sentiment")),
        relevance=RELEVANCE_EXPLICIT if kind == "explicit" else RELEVANCE_ALIAS,
        novelty=1.0,
        credibility=max(0.0, min(1.0, cred)),
        sources=[Source(url=str(row.get("url") or ""), publisher=source, published_at=pub,
                        quote=headline[:300], verified=False)],
        origin="webhook",
    )


def match_tickers(body: WebhookBody, movers: MoversMap) -> dict[str, str]:
    """{ticker: "explicit" | "alias"}, restricted to the watched universe."""
    explicit = list(body.tickers) + _CASHTAG.findall(body.headline)
    out = {t: "explicit" for t in explicit if movers.knows(t)}
    if out:
        return out
    hits: set[str] = set()
    for c in body.companies:
        hits |= movers.lookup_company(c)
    if not hits:
        hits = movers.match_text(body.headline) | movers.match_text(body.summary or "")
    return {t: "alias" for t in sorted(hits)}


# ------------------------------------------------------------ rate limiter ----

class TokenBucket:
    def __init__(self, per_min: float, burst: Optional[float] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.per_min = float(per_min)
        self.rate = max(0.0, per_min) / 60.0
        self.cap = float(burst if burst is not None else max(1.0, per_min / 4))
        self.tokens = self.cap
        self.clock = clock
        self.t = clock()

    def take(self) -> bool:
        now = self.clock()
        self.tokens = min(self.cap, self.tokens + max(0.0, now - self.t) * self.rate)
        self.t = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


# ------------------------------------------------------------------ intake ----

@dataclass
class SourceConfig:
    name: str
    enabled: bool = True
    credibility: float = DEFAULT_CREDIBILITY
    rate_per_min: int = DEFAULT_RATE_PER_MIN


@dataclass
class IntakeResult:
    status: int
    body: dict = field(default_factory=dict)


class WebhookIntake:
    """Verifies, stores, matches and dispatches webhook events. One per process.

    secrets    mapping or callable: source name → HMAC secret (missing/short = unknown)
    store      a ``store.PathAStore`` (or a fake with insert_event / update_event /
               list_webhook_sources)
    movers     a MoversMap, or a zero-arg callable returning the current one
    clock      wall clock (tz-aware UTC) for the timestamp window and stored times;
    monotonic  drives debounce, rate buckets and the idempotency cache
    """

    def __init__(self, *, secrets: SecretLookup, store: Any,
                 movers: Union[MoversMap, Callable[[], MoversMap]],
                 clock: Callable[[], datetime] = _utcnow,
                 monotonic: Callable[[], float] = time.monotonic,
                 debounce_s: float = DEBOUNCE_S,
                 global_rate_per_min: float = GLOBAL_RATE_PER_MIN):
        self._secrets = secrets
        self._store = store
        self._movers = movers
        self._clock = clock
        self._mono = monotonic
        self._debounce_s = debounce_s
        self._global = TokenBucket(global_rate_per_min, clock=monotonic)
        self._buckets: dict[str, TokenBucket] = {}
        self._seen: "OrderedDict[tuple[str, str], float]" = OrderedDict()
        self._last_fire: dict[str, float] = {}
        self._sources: dict[str, SourceConfig] = {}
        self._sources_at: Optional[float] = None       # last successful load
        self._sources_tried_at: Optional[float] = None
        self._lock = asyncio.Lock()
        self.counters: dict[str, int] = {k: 0 for k in (
            "received", "accepted", "duplicate", "unauthorized", "rate_limited", "invalid",
            "too_large", "dispatched", "deferred", "debounced", "unmatched", "store_errors")}

    # -------------------------------------------------------------- helpers --

    def _secret_for(self, source: str) -> Optional[Union[str, bytes]]:
        try:
            s = self._secrets(source) if callable(self._secrets) else self._secrets.get(source)
        except Exception:
            return None
        return s if isinstance(s, (str, bytes)) and len(s) >= MIN_SECRET_LEN else None

    def movers(self) -> MoversMap:
        return self._movers() if callable(self._movers) else self._movers

    async def _source_config(self, name: str) -> Optional[SourceConfig]:
        """The source's switches. None = no ``pa_webhook_sources`` read has ever
        succeeded → fail closed (a switched-off source must never slip through on a
        cold start). The first load is retried at most every SOURCE_RETRY_S; after
        one success, a failed refresh keeps the last good copy."""
        now = self._mono()
        if self._sources_at is None:
            due = self._sources_tried_at is None or now - self._sources_tried_at >= SOURCE_RETRY_S
        else:
            due = now - self._sources_at > SOURCE_REFRESH_S
        if due:
            self._sources_tried_at = now
            try:
                rows = await self._store.list_webhook_sources()
            except Exception:
                rows = None
            if rows is not None:                      # unknown → keep the last good copy
                cfg: dict[str, SourceConfig] = {}
                for r in rows:
                    n = str(r.get("name") or "")
                    if not SOURCE_RE.match(n):
                        continue
                    try:
                        c = r.get("credibility")
                        cred = float(c) if c is not None else DEFAULT_CREDIBILITY
                        rate = int(r.get("rate_per_min") or DEFAULT_RATE_PER_MIN)
                    except (TypeError, ValueError):
                        cred, rate = DEFAULT_CREDIBILITY, DEFAULT_RATE_PER_MIN
                    cfg[n] = SourceConfig(n, r.get("enabled") is not False,
                                          max(0.0, min(1.0, cred)), max(1, rate))
                self._sources = cfg
                self._sources_at = now
            elif self._sources_at is not None:
                self._sources_at = now                # keep the last good copy; retry later
        if self._sources_at is None:
            return None
        return self._sources.get(name) or SourceConfig(name)

    def _seen_check(self, key: tuple[str, str]) -> bool:
        now = self._mono()
        while self._seen:
            _, t = next(iter(self._seen.items()))
            if now - t <= IDEMPOTENCY_TTL_S and len(self._seen) <= IDEMPOTENCY_MAX:
                break
            self._seen.popitem(last=False)
        return key in self._seen

    def _remember(self, key: tuple[str, str]) -> None:
        self._seen[key] = self._mono()
        self._seen.move_to_end(key)

    def _debounced(self, ticker: str) -> bool:
        t = self._last_fire.get(ticker)
        return t is not None and self._mono() - t < self._debounce_s

    def stats(self) -> dict:
        """JSON-safe counters for the status endpoint (no secrets, no headers)."""
        return {"counters": dict(self.counters), "sources_known": sorted(self._sources),
                "idempotency_keys": len(self._seen)}

    # ---------------------------------------------------------------- handle --

    async def handle(self, headers: Mapping[str, str], body: bytes,
                     submit: Optional[Submit] = None) -> IntakeResult:
        """Never raises: every outcome is an IntakeResult (status + JSON body)."""
        self.counters["received"] += 1
        try:
            return await self._handle(headers, body, submit)
        except IntakeError as e:
            key = {401: "unauthorized", 413: "too_large", 429: "rate_limited"}.get(
                e.status, "invalid")
            self.counters[key] += 1
            return IntakeResult(e.status, {"ok": False, "error": e.detail})
        except Exception as exc:                      # a bug must not 500 the sender loop
            log.error("[path_a] webhook error: %s", type(exc).__name__)
            return IntakeResult(500, {"ok": False, "error": "internal error"})

    async def _handle(self, headers: Mapping[str, str], body: bytes,
                      submit: Optional[Submit]) -> IntakeResult:
        h = {str(k).lower(): str(v) for k, v in headers.items()}
        if not self._global.take():
            raise IntakeError(429, "rate limited")
        if len(body) > MAX_BODY_BYTES:
            raise IntakeError(413, "body too large")

        # --- auth on the raw bytes, before any parsing (fail closed, generic 401)
        source = h.get(HDR_SOURCE, "").strip()
        ts = h.get(HDR_TIMESTAMP, "").strip()
        sig = h.get(HDR_SIGNATURE, "")
        if not SOURCE_RE.match(source) or not _TS_RE.match(ts) or not sig:
            raise _unauthorized()
        secret = self._secret_for(source)
        if secret is None:
            raise _unauthorized()
        if not verify_signature(secret, ts, body, sig):
            raise _unauthorized()
        now = self._clock()
        if abs(now.timestamp() - int(ts)) > TIMESTAMP_TOLERANCE_S:
            raise _unauthorized()
        cfg = await self._source_config(source)
        if cfg is None or not cfg.enabled:
            raise _unauthorized()
        bucket = self._buckets.get(source)
        if bucket is None or bucket.per_min != cfg.rate_per_min:
            bucket = self._buckets[source] = TokenBucket(cfg.rate_per_min, clock=self._mono)
        if not bucket.take():
            raise IntakeError(429, "rate limited")

        # --- parse + validate (authenticated sender: reasons are fine now)
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise IntakeError(400, "body is not valid JSON") from None
        ev = validate_body(data, now)
        if ev.source != source:
            raise IntakeError(422, "body source does not match X-PathA-Source")

        key = (ev.source, ev.id)
        event_key = f"{ev.source}:{ev.id}"
        async with self._lock:
            if self._seen_check(key):
                self.counters["duplicate"] += 1
                return IntakeResult(200, {"ok": True, "duplicate": True, "event": event_key})
            matches = match_tickers(ev, self.movers())
            row = {
                "source": ev.source, "event_id": ev.id, "received_at": now,
                "published_at": ev.published_at, "headline": ev.headline, "url": ev.url,
                "summary": ev.summary,
                "sentiment": None if ev.sentiment is None else str(ev.sentiment),
                "tickers": list(ev.tickers), "companies": list(ev.companies),
                "matched_tickers": sorted(matches), "match_kinds": matches,
                "credibility": cfg.credibility,
                # pessimistic: a matched row is 'deferred' until dispatch is confirmed,
                # so a failed status update still leaves it for the 04:00 replay
                "status": "deferred" if matches else "unmatched", "origin": "webhook",
                "raw": ev.raw,
            }
            created = await self._store.insert_event(row)
            if created is False:                      # already in pa_events
                self._remember(key)
                self.counters["duplicate"] += 1
                return IntakeResult(200, {"ok": True, "duplicate": True, "event": event_key})
            self._remember(key)
            if created is None:
                # Store down: still dispatch (breaking news beats bookkeeping); the
                # in-process cache keeps a retry from dispatching twice.
                self.counters["store_errors"] += 1
                log.warning("[path_a] webhook %s: event not stored (store unavailable)",
                            ev.source)

            # --- dispatch, per ticker (leading-edge debounce)
            per: dict[str, str] = {}
            for t, kind in sorted(matches.items()):
                if self._debounced(t):
                    per[t] = "debounced"
                    continue
                ok = False
                if submit is not None:
                    try:
                        ok = bool(submit(t, news_item_from_row(row, t, cfg.credibility, kind),
                                         event_key))
                    except Exception as exc:
                        log.error("[path_a] webhook submit %s failed: %s", t,
                                  type(exc).__name__)
                        ok = False
                if ok:
                    self._last_fire[t] = self._mono()
                per[t] = "dispatched" if ok else "deferred"
        status = next((s for s in STATUS_ORDER if s in per.values()), "unmatched")
        for s in per.values():
            self.counters[s] += 1
        if not per:
            self.counters["unmatched"] += 1
        stored = created is True
        if stored and matches:
            stored = bool(await self._store.update_event(ev.source, ev.id, {
                "status": status, "dispatch": per}))
        self.counters["accepted"] += 1
        return IntakeResult(202, {"ok": True, "event": event_key, "status": status,
                                  "matched": per, "stored": stored})
