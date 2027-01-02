"""X posts from the watched accounts, through the X API v2 filtered stream (§18.2).

Pay-per-use X API: push-to-webhook delivery is Enterprise-only, so we hold ONE
streaming connection (``GET /2/tweets/search/stream``, one connection per
project on pay-per-use) and X pushes every post matching our rules down it
within seconds. Nothing is polled. Billing is per post delivered ($0.005), so the
rules are narrow: ``from:`` each watched handle, retweets excluded. Replies BY a
watched account are kept; replies TO it are not (that is the noisy part).

Rules: generated from ``Targets.x_handles``, packed into
``(from:a OR from:b …) -is:retweet`` rules of ≤ 1024 chars, each tagged
``pa:<hash>``. The X app is shared with soljet-postiz, so only rules whose tag
starts with ``pa:`` are ever deleted. Synced at most once a minute, and only
when the desired set changed. X applies rule changes to an open stream within
~20 s, so a change never needs a reconnect.

Auth: ``x_bearer_token`` if set, else an app-only token minted from
``x_api_key`` / ``x_api_secret`` (``POST /oauth2/token``, client credentials).
Held in memory only; never logged.

States: ``no_key`` (no credentials), ``key_rejected`` (credentials are configured
and X refuses them — a token request rejected, a configured bearer answered 401, or
a token we minted answered 401 twice in a row), ``no_credit`` (X says the
credits are depleted / spend cap / usage cap — retried every 15 min), ``off``
(no handles to follow → no connection, no cost), ``up``, ``down``.
Backoff per X's guidance: network errors linear 250 ms → 16 s; HTTP errors
exponential 5 s → 320 s; 429 exponential from 60 s.

A refused connection (429) is handled by what X says, not blindly (owner, 2026-12-29:
after a network outage the stream stayed down ~15 minutes on 60 → 120 → 240 → 480 s):
- X's own words are kept (``problem_brief``), shown in the health line and logged;
- "connection limit" (X still holds our previous connection — it never saw it close):
  one try a minute, not doubled, because X frees it on its own;
- a rate limit that names its reset time: wait until then, no longer;
- anything else: the 60 s doubling above.
The waiting state lives on the listener, not in ``_run``: the service restarts the task
when the engine lease is lost and retaken, and a restart must not start hammering X
from zero again. A refused connect is not billed — X bills per post delivered and per
lookup.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time as _time
from datetime import date, datetime
from typing import Any, Awaitable, Callable, Iterable, Optional, Sequence

import httpx

from app.path_a.listen.listeners.base import (Emit, Health, SeenSet, clean_line, parse_iso,
                                              utcnow)
from app.path_a.listen.models import MAX_HEADLINE, MAX_TEXT, RawItem, Targets
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

log = logging.getLogger("edgelane.path_a.listen.x_stream")

API = "https://api.x.com"
TOKEN_URL = f"{API}/oauth2/token"
RULES_URL = f"{API}/2/tweets/search/stream/rules"
STREAM_URL = f"{API}/2/tweets/search/stream"
STREAM_PARAMS = {
    "tweet.fields": "created_at,author_id,referenced_tweets,note_tweet,entities",
    "expansions": "author_id",
    "user.fields": "username",
}
TAG_PREFIX = "pa:"
RULE_MAX_CHARS = 1024
RULE_SUFFIX = " -is:retweet"
HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
CREDIT_MARKERS = ("credits-depleted", "spend-cap-reached", "usage-capped")
STALL_S = 30.0                   # no bytes (data or keep-alive) this long → reconnect
RULE_SYNC_MIN_S = 60.0
NO_CREDIT_RETRY_S = 900.0
NO_KEY_RECHECK_S = 300.0
IDLE_RECHECK_S = 60.0            # no handles: look again this often
NET_STEP_S, NET_MAX_S = 0.25, 16.0
HTTP_START_S, HTTP_MAX_S = 5.0, 320.0
RATE_START_S, RATE_MAX_S = 60.0, 960.0
CONN_LIMIT_FLAT_TRIES = 10       # "connection limit": one try a minute this often, then doubling
RATE_RESET_SLACK_S = 2.0         # past the reset time X named, before the next try
RATE_RESET_MIN_S = 15.0          # never sooner than this, whatever the reset time says
STALE_TOKEN_WINDOW_S = 120.0     # a second 401 this soon, on a freshly minted token: refused
MAX_DOUBLINGS = 16               # 2 ** n is capped here: the counters outlive a task restart, and
                                 # days of refusals must not overflow a float inside the handler
CONN_LIMIT_MARKERS = ("toomanyconnections", "maximum allowed connection")
PROBLEM_FIELDS = ("title", "detail", "connection_issue")
MAX_PROBLEM_CHARS = 160
MAX_ERROR_BODY = 4096
USERS_URL = f"{API}/2/users/by"
POST_URL = f"{API}/2/tweets"
POST_ID_RE = re.compile(r"^\d{1,25}$")
POST_PARAMS = {"tweet.fields": "author_id,note_tweet", "expansions": "author_id",
               "user.fields": "username"}
POST_LOOKUP_TIMEOUT_S = 4.0      # a parent read never holds the stream longer than this
# url + entities: the website on the profile (the account check ties an account to
# its company by it); created_at: how old the account is; affiliation: X's own
# organisation badge — whose account the company says this is (x_verify.py)
USER_FIELDS = ("verified,verified_type,protected,public_metrics,description,name,url,"
               "entities,created_at,affiliation")
LOOKUP_UNITS = 2                 # a user read (~$0.01) = 2 post reads ($0.005) toward the cap
RULE_RETRY_S = 600.0             # rules X refused: retry this often, not every minute
CAP_RECHECK_S = 60.0
USAGE_RETRY_S = 60.0             # the day's usage couldn't be read: stream held, retry
USAGE_FLUSH_POSTS = 50           # persist the day's usage every this many posts


# ---------------------------------------------------------------- pure helpers

def normalize_handles(handles: Iterable[str]) -> list[str]:
    """Valid X usernames, lower-case, no '@', sorted and unique."""
    out = set()
    for h in handles:
        if not isinstance(h, str):
            continue
        h = h.strip().lstrip("@").lower()
        if HANDLE_RE.match(h):
            out.add(h)
    return sorted(out)


def rule_tag(value: str) -> str:
    return TAG_PREFIX + hashlib.sha1(value.encode("utf-8")).hexdigest()[:12]


def _rule_value(handles: Sequence[str]) -> str:
    if len(handles) == 1:
        return f"from:{handles[0]}{RULE_SUFFIX}"
    return "(" + " OR ".join(f"from:{h}" for h in handles) + ")" + RULE_SUFFIX


def pack_rules(handles: Iterable[str], max_chars: int = RULE_MAX_CHARS) -> list[dict]:
    """Handles → rules ``{"value", "tag"}``, each value ≤ ``max_chars``. Deterministic
    (sorted handles, greedy packing), so the same set always gives the same rules."""
    rules: list[dict] = []
    group: list[str] = []
    for h in normalize_handles(handles):
        trial = group + [h]
        if group and len(_rule_value(trial)) > max_chars:
            v = _rule_value(group)
            rules.append({"value": v, "tag": rule_tag(v)})
            group = [h]
        else:
            group = trial
    if group:
        v = _rule_value(group)
        rules.append({"value": v, "tag": rule_tag(v)})
    return rules


def diff_rules(existing: Iterable[dict], desired: Iterable[dict]) -> tuple[list[str], list[dict]]:
    """→ (rule ids to delete, rules to add). Only OUR rules (tag ``pa:…``) are ever
    deleted; a rule of ours is kept when its value is still desired."""
    ours = [r for r in existing if isinstance(r, dict)
            and str(r.get("tag") or "").startswith(TAG_PREFIX) and r.get("id")]
    want = {r["value"]: r for r in desired}
    have_values = {r.get("value") for r in ours}
    delete = [str(r["id"]) for r in ours if r.get("value") not in want]
    add = [r for v, r in want.items() if v not in have_values]
    return delete, add


def rule_add_problems(body: Any) -> list[str]:
    """Problems in a 2xx add-rules answer: meta.summary not_created / invalid, errors."""
    out: list[str] = []
    if not isinstance(body, dict):
        return out
    summ = ((body.get("meta") or {}).get("summary") or {}) if isinstance(body.get("meta"), dict) else {}
    for k in ("not_created", "invalid"):
        try:
            n = int(summ.get(k) or 0)
        except (TypeError, ValueError):
            n = 0
        if n:
            out.append(f"{n} {k.replace('_', ' ')}")
    for e in body.get("errors") or []:
        if isinstance(e, dict):
            out.append(str(e.get("title") or e.get("detail") or "error")[:80])
    return out


def problem_text(body: Any) -> str:
    """Flatten an X error body to one lowercase string for marker checks."""
    try:
        return json.dumps(body).lower() if not isinstance(body, str) else body.lower()
    except (TypeError, ValueError):
        return str(body).lower()


def is_credit_problem(body: Any) -> bool:
    t = problem_text(body)
    return any(m in t for m in CREDIT_MARKERS)


def is_conn_limit(body: Any) -> bool:
    """X refuses a second connection while it still holds our previous one."""
    t = problem_text(body)
    return any(m in t for m in CONN_LIMIT_MARKERS)


def problem_brief(body: Any) -> str:
    """X's own short words for a refusal — the problem's title / detail /
    connection_issue only (an X problem body carries no secret), one line, capped."""
    parts: list[str] = []
    probs = [body] if isinstance(body, dict) else []
    if isinstance(body, dict) and isinstance(body.get("errors"), list):
        probs += [e for e in body["errors"] if isinstance(e, dict)]
    for p in probs:
        for k in PROBLEM_FIELDS:
            v = p.get(k)
            if isinstance(v, str) and v.strip() and v.strip() not in parts:
                parts.append(v.strip())
    if not parts and isinstance(body, str):
        parts.append(body.strip())
    return clean_line(" — ".join(parts), MAX_PROBLEM_CHARS) if parts else ""


def _header_num(headers: Any, name: str) -> Optional[float]:
    try:
        v = float(headers.get(name))
    except (TypeError, ValueError, AttributeError):
        return None
    return v if v == v and abs(v) != float("inf") else None      # not NaN / inf


def rate_wait(tries: int, *, conn_limit: bool, reset_at: Optional[float],
              remaining: Optional[float], now: float) -> float:
    """Seconds to wait after a 429, on the ``tries``-th refusal in a row (0 = first)."""
    if conn_limit:
        over = max(0, tries - CONN_LIMIT_FLAT_TRIES + 1)
        return min(RATE_MAX_S, RATE_START_S * 2 ** min(over, MAX_DOUBLINGS))
    if reset_at is not None and (remaining is None or remaining <= 0):
        until = reset_at - now + RATE_RESET_SLACK_S
        if 0 < until <= RATE_MAX_S:
            return max(RATE_RESET_MIN_S, until)
    return min(RATE_MAX_S, RATE_START_S * 2 ** min(max(0, tries), MAX_DOUBLINGS))


def _parent_ref(refs: Sequence[Any]) -> dict:
    """The post this one answers (a reply's parent first, else the quoted post) —
    its id comes with every stream line at no charge. {} when there is none."""
    by = {str(r.get("type")): str(r.get("id")) for r in refs
          if isinstance(r, dict) and POST_ID_RE.match(str(r.get("id") or ""))}
    for kind, key in (("reply", "replied_to"), ("quote", "quoted")):
        if by.get(key):
            return {"parent_id": by[key], "parent_kind": kind}
    return {}


def parse_parent(body: Any) -> Optional[dict]:
    """A single-post lookup's body → {"id", "author", "text"} (None: gone / malformed)."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or not data.get("id"):
        return None
    note = data.get("note_tweet")
    text = note.get("text") if isinstance(note, dict) and isinstance(note.get("text"), str) \
        else data.get("text")
    text = " ".join(str(text or "").split())[:MAX_TEXT]
    if not text:
        return None
    author = None
    users = (body.get("includes") or {}).get("users") if isinstance(body.get("includes"), dict) \
        else None
    for u in users or []:
        if isinstance(u, dict) and str(u.get("id")) == str(data.get("author_id")):
            author = str(u.get("username") or "").strip().lower() or None
            break
    return {"id": str(data["id"]), "author": author, "text": text}


def parse_post(obj: dict, heard_at: datetime) -> Optional[RawItem]:
    """One stream line's JSON → RawItem (None for retweets / malformed / errors)."""
    data = obj.get("data") if isinstance(obj, dict) else None
    if not isinstance(data, dict) or not data.get("id"):
        return None
    refs = data.get("referenced_tweets") if isinstance(data.get("referenced_tweets"), list) else []
    ref_types = {str(r.get("type")) for r in refs if isinstance(r, dict)}
    if "retweeted" in ref_types:
        return None
    text = data.get("text") if isinstance(data.get("text"), str) else ""
    note = data.get("note_tweet")
    full = note.get("text") if isinstance(note, dict) and isinstance(note.get("text"), str) else text
    headline = clean_line(text or full, MAX_HEADLINE)
    if not headline:
        return None
    users = (obj.get("includes") or {}).get("users") if isinstance(obj.get("includes"), dict) else None
    username = None
    for u in users or []:
        if isinstance(u, dict) and str(u.get("id")) == str(data.get("author_id")):
            username = str(u.get("username") or "").strip().lower() or None
            break
    pid = str(data["id"])
    url = (f"https://x.com/{username}/status/{pid}" if username
           else f"https://x.com/i/web/status/{pid}")
    rules = [str(r.get("tag")) for r in obj.get("matching_rules") or []
             if isinstance(r, dict) and r.get("tag")]
    ents = data.get("entities") if isinstance(data.get("entities"), dict) else {}
    cashtags = [str(c.get("tag")).upper() for c in ents.get("cashtags") or []
                if isinstance(c, dict) and c.get("tag")][:10]
    return RawItem(platform="x", item_key=f"x-{pid}", headline=headline, heard_at=heard_at,
                   published_at=parse_iso(data.get("created_at")), url=url, author=username,
                   symbols=(), text=" ".join(str(full).split())[:MAX_TEXT],
                   meta={"is_reply": "replied_to" in ref_types,
                         "is_quote": "quoted" in ref_types, "rules": rules,
                         "cashtags": cashtags, **_parent_ref(refs)})


# ------------------------------------------------------------------ errors --

def _bearer_of(r: httpx.Response) -> Optional[str]:
    """The bearer token the request behind ``r`` carried (None when it cannot be told).
    Compared in memory only — never logged, never put in a message."""
    try:
        v = r.request.headers.get("authorization") or ""
    except RuntimeError:                       # a response with no request attached
        return None
    return v[7:] if v[:7].lower() == "bearer " else None


class NoKey(Exception):
    pass


class KeyRejected(NoKey):
    """Credentials are configured and X refuses them — not "no key"."""


class TokenStale(NoKey):
    """A token minted from key + secret answered 401 once: it may only have expired or
    been revoked. It is dropped and a new one is asked for at the next try — not yet a
    verdict on the credentials."""


class NoCredit(Exception):
    pass


class HTTPFail(Exception):
    def __init__(self, status: int, detail: str = "", *, problem: str = "",
                 conn_limit: bool = False, reset_at: Optional[float] = None,
                 remaining: Optional[float] = None):
        super().__init__(f"{status} {detail}".strip())
        self.status = status
        self.problem = problem            # X's own short words (``problem_brief``)
        self.conn_limit = conn_limit      # X still holds our previous connection
        self.reset_at = reset_at          # epoch seconds X named for the rate limit
        self.remaining = remaining


def _lookup_reason(e: BaseException) -> str:
    """A safe one-line reason for a failed X call: the HTTP status / problem kind,
    never headers, tokens or bodies."""
    if isinstance(e, HTTPFail):
        return f"HTTP {e.status}"
    if isinstance(e, NoCredit):
        return "credits depleted / spend cap (X console)"
    if isinstance(e, NoKey):
        return "unauthorized (key / bearer)"
    return type(e).__name__


class CapReached(Exception):
    """The day's X post cap is used up: the stream stays closed until the next ET day."""


class StreamError(Exception):
    """An error line inside an open stream (operational disconnect etc.)."""


# ---------------------------------------------------------------- listener --

class XStreamListener:
    name = "x"

    def __init__(self, settings: Any, *, transport: Optional[httpx.AsyncBaseTransport] = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], datetime] = utcnow,
                 monotonic: Callable[[], float] = _time.monotonic,
                 stall_s: float = STALL_S, seen_cap: int = 5000,
                 limits: Optional[Callable[[], Any]] = None, usage: Any = None):
        self._settings = settings
        # ``usage`` persists the day's billed units (pa_x_usage) so a restart can't
        # reset the daily cap: ``x_usage(day) -> {posts, lookups} | None`` and
        # ``save_x_usage(day, posts, lookups)``. With one, the stream is held until
        # today's usage has been read. None = memory only (tests).
        self._usage = usage
        # ``limits()`` → the listen settings (x_max_handles, x_daily_post_cap); None
        # = no caps (tests). Read live, so a DB change applies at once.
        self._limits = limits
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._mono = monotonic
        self.stall_s = stall_s
        self._client: Optional[httpx.AsyncClient] = None
        self._bearer: Optional[str] = None
        self._bearer_minted = False         # from key + secret (not a configured bearer)
        self._unauth_at: Optional[float] = None   # when a minted token last got a 401
        self._desired: list[dict] = []
        self._synced: Optional[tuple[str, ...]] = None     # rule values last applied
        self._synced_at: Optional[float] = None
        self._handles: frozenset[str] = frozenset()
        self._seen = SeenSet(seen_cap)
        self._health = Health()
        self._lock = asyncio.Lock()
        self.rule_syncs = 0
        self._units_day: Optional[date] = None
        self.posts_today = 0                      # posts delivered (billed)
        self.lookups_today = 0                    # user lookups (billed, 2 units each)
        self.parents_today = 0                    # parent posts read (counted in posts_today)
        # why the last user lookup gave nothing (owner review 2026-12-22: "lookup
        # failed or X cap reached" told them neither) — a reason, never a secret
        self.last_lookup_error: Optional[str] = None
        self._usage_day: Optional[date] = None    # the ET day whose usage is seeded
        self._saved_posts = 0
        self.rule_problems: list[str] = []
        self._rule_retry_at: Optional[float] = None
        self._session_ok = False
        self._ever_synced = False
        # Reconnect waits, kept across ``run()`` calls (see the module note): failures
        # in a row per kind, and the moment before which no connection is tried.
        self._net_n = self._http_n = self._rate_n = 0
        self._hold_until: Optional[float] = None          # monotonic
        self._hold_why = ""
        self._failing = ""                                # the failure last logged
        self.dropped_handles = 0

    # ------------------------------------------------------------- surface --

    def set_targets(self, targets: Targets) -> None:
        try:
            handles = frozenset(normalize_handles(
                [*targets.x_handles.keys(), *(targets.global_handles or ()),
                 *(targets.btc_handles or ())]))
        except Exception:                                         # noqa: BLE001
            return
        cap = self._max_handles()
        if cap is not None and len(handles) > cap:
            # the service orders rows manual-first; here we only enforce the count
            keep = [h for h in normalize_handles(
                [*(targets.global_handles or ()), *(targets.btc_handles or ()),
                 *targets.x_handles.keys()])][:cap]
            self.dropped_handles = len(handles) - len(keep)
            handles = frozenset(keep)
        else:
            self.dropped_handles = 0
        if handles != self._handles:
            self._handles = handles
            self._desired = pack_rules(handles)

    def follows(self, handle: str) -> bool:
        """Is this X account in the stream's rules (the coverage labels)?"""
        return str(handle or "").strip().lstrip("@").lower() in self._handles

    def health(self) -> dict:
        return {**self._health.as_dict(), "handles": len(self._handles),
                "rules": len(self._desired), "units_today": self.units_today,
                "daily_cap": self._post_cap(), "posts_today": self.posts_today,
                "lookups_today": self.lookups_today, "parents_today": self.parents_today,
                "last_lookup_error": self.last_lookup_error,
                "dropped_handles": self.dropped_handles,
                "rule_problems": list(self.rule_problems)[:5]}

    # ----------------------------------------------------------------- caps --

    def _lim(self, name: str) -> Optional[float]:
        if self._limits is None:
            return None
        try:
            v = getattr(self._limits(), name, None)
            return None if v is None else float(v)
        except Exception:                                         # noqa: BLE001
            return None

    def _max_handles(self) -> Optional[int]:
        v = self._lim("x_max_handles")
        return None if v is None else max(0, int(v))

    def _post_cap(self) -> Optional[int]:
        v = self._lim("x_daily_post_cap")
        return None if v is None else max(0, int(v))

    @property
    def units_today(self) -> int:
        """Posts delivered + 2 × user lookups, today (ET)."""
        return self.posts_today + LOOKUP_UNITS * self.lookups_today

    def _today(self) -> date:
        return self._clock().astimezone(ET).date()

    def _roll_units(self) -> None:
        d = self._today()
        if d != self._units_day:
            # running across ET midnight: we counted the whole new day ourselves
            was_seeded = self._usage_day is not None and self._usage_day == self._units_day
            self._units_day, self.posts_today, self.lookups_today = d, 0, 0
            self.parents_today = 0
            self._saved_posts = 0
            if was_seeded:
                self._usage_day = d

    def usage_ready(self) -> bool:
        self._roll_units()
        return self._usage is None or self._usage_day == self._units_day

    async def seed_usage(self) -> bool:
        """Read today's persisted usage (after a restart). False = read failed."""
        self._roll_units()
        if self._usage is None or self._usage_day == self._units_day:
            return True
        day = self._units_day
        try:
            row = await self._usage.x_usage(day)
        except Exception:                                         # noqa: BLE001
            row = None
        if not isinstance(row, dict):
            return False
        try:
            posts, lookups = int(row.get("posts") or 0), int(row.get("lookups") or 0)
        except (TypeError, ValueError):
            return False
        self.posts_today = max(self.posts_today, posts)
        self.lookups_today = max(self.lookups_today, lookups)
        self._saved_posts = self.posts_today
        self._usage_day = day
        return True

    async def flush_usage(self, *, force: bool = False) -> None:
        """Persist today's usage every USAGE_FLUSH_POSTS posts (or now). Never raises."""
        if self._usage is None or self._usage_day is None or self._usage_day != self._units_day:
            return
        if not force and self.posts_today - self._saved_posts < USAGE_FLUSH_POSTS:
            return
        try:
            ok = await self._usage.save_x_usage(self._units_day, self.posts_today,
                                                self.lookups_today)
        except Exception:                                         # noqa: BLE001
            ok = False
        if ok:
            self._saved_posts = self.posts_today
        else:
            log.warning("x stream: usage save failed (kept in memory)")

    def cap_reached(self) -> bool:
        self._roll_units()
        cap = self._post_cap()
        return cap is not None and self.units_today >= cap

    def _charge_lookups(self, n: int) -> bool:
        """Book ``n`` user lookups toward today's cap. False (nothing booked) if that
        would cross it, or today's usage isn't known yet."""
        if not self.usage_ready():
            return False
        cap = self._post_cap()
        if cap is not None and self.units_today + LOOKUP_UNITS * n > cap:
            return False
        self.lookups_today += max(0, int(n))
        return True

    async def lookup_users(self, usernames: Sequence[str]) -> Optional[dict[str, Optional[dict]]]:
        """One batched user lookup (≤ 100). → {handle(lower): user dict | None (not
        found / suspended)}; None when the call failed or the cap refused it.
        Each name is charged ``LOOKUP_UNITS`` toward the daily cap."""
        names = [h for h in normalize_handles(usernames)][:100]
        if not names:
            return {}
        if not self.usage_ready():
            self.last_lookup_error = "X usage not read yet (cap unknown) — waiting"
            return None
        if not self._charge_lookups(len(names)):
            self.last_lookup_error = (f"X daily cap reached: {self.units_today}/"
                                      f"{self._post_cap()} units today ({self.posts_today} "
                                      f"posts + {self.lookups_today} lookups × {LOOKUP_UNITS})")
            return None
        await self.flush_usage(force=True)
        try:
            h = await self._auth_headers()
            r = await self._http().get(USERS_URL, headers=h,
                                       params={"usernames": ",".join(names),
                                               "user.fields": USER_FIELDS})
            body = self._check(r, "user lookup")
        except Exception as e:                                    # noqa: BLE001
            self.last_lookup_error = "X API lookup failed: " + _lookup_reason(e)
            log.warning("x stream: user lookup failed: %s", self.last_lookup_error)
            return None
        self.last_lookup_error = None
        out: dict[str, Optional[dict]] = {n: None for n in names}
        for u in (body.get("data") or []) if isinstance(body, dict) else []:
            if isinstance(u, dict) and u.get("username"):
                out[str(u["username"]).lower()] = u
        return out

    async def lookup_post(self, post_id: str) -> Any:
        """One post by id (the parent of a thin reply). Three answers:

        - ``{"id", "author", "text"}`` — read;
        - ``False`` — X answered and the post is gone / private (final: don't retry);
        - ``None`` — not read this time (usage unknown, the daily cap, a timeout or an
          error): the caller may try again later.

        Billed like a delivered post: one unit toward the cap, booked before the call
        (a failed call still counts — we don't know what X bills). Sign-in and the
        read together never take longer than ``POST_LOOKUP_TIMEOUT_S``."""
        pid = str(post_id or "")
        if not POST_ID_RE.match(pid) or not self.usage_ready():
            return None
        self._roll_units()
        cap = self._post_cap()
        if cap is not None and self.units_today + 1 > cap:
            self.last_lookup_error = "X daily cap reached (parent post not read)"
            return None
        self.posts_today += 1
        self.parents_today += 1

        async def read() -> Any:
            h = await self._auth_headers()
            r = await self._http().get(f"{POST_URL}/{pid}", headers=h, params=POST_PARAMS)
            return self._check(r, "post lookup")
        try:
            body = await asyncio.wait_for(read(), POST_LOOKUP_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:                                    # noqa: BLE001
            self.last_lookup_error = "X API post lookup failed: " + _lookup_reason(e)
            return None
        got = parse_parent(body)
        return got if got is not None else False

    async def run(self, emit: Emit) -> None:
        if self._lock.locked():                    # one stream connection per project
            log.warning("x stream: run() already active — second call ignored")
            return
        async with self._lock:
            try:
                await self._run(emit)
            finally:
                try:
                    await asyncio.wait_for(self.flush_usage(force=True), 5.0)
                except BaseException:                             # noqa: BLE001
                    pass                    # stopping: never block or raise here
                if self._client is not None:
                    try:
                        await self._client.aclose()
                    except Exception:                             # noqa: BLE001
                        pass
                    self._client = None

    # ------------------------------------------------------------ internals --

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(connect=10.0, read=self.stall_s, write=10.0, pool=10.0),
                headers={"User-Agent": "FacadesSimmer/1.0"})
        return self._client

    def _creds(self) -> tuple[str, str, str]:
        g = lambda k: str(getattr(self._settings, k, "") or "").strip()   # noqa: E731
        return g("x_bearer_token"), g("x_api_key"), g("x_api_secret")

    def _have_creds(self) -> bool:
        bearer, key, secret = self._creds()
        return bool(bearer or (key and secret))

    async def _token(self) -> str:
        if self._bearer:
            return self._bearer
        bearer, key, secret = self._creds()
        if bearer:
            self._bearer, self._bearer_minted = bearer, False
            return bearer
        if not (key and secret):
            raise NoKey("X_API_KEY / X_API_SECRET not set")
        r = await self._http().post(TOKEN_URL, data={"grant_type": "client_credentials"},
                                    auth=(key, secret))
        if r.status_code in (401, 403):
            body = _json_or_text(r)
            if is_credit_problem(body):
                raise NoCredit("credits depleted")
            raise KeyRejected(f"token request rejected ({r.status_code})")
        if r.status_code != 200:
            raise HTTPFail(r.status_code, "token request")
        try:
            tok = r.json().get("access_token")
        except ValueError:
            tok = None
        if not tok:
            raise HTTPFail(r.status_code, "token response without access_token")
        self._bearer, self._bearer_minted = str(tok), True
        return self._bearer

    def _unauthorized(self, what: str, used: Optional[str] = None) -> NoKey:
        """A 401 on a call or on the stream; the token is dropped either way. A
        configured bearer: refused. A token we minted may only have expired (review
        2026-12-29) — a first 401 asks for a new one; another within
        ``STALE_TOKEN_WINDOW_S``, so on the fresh token, is a refusal. By the clock, not
        a counter a later success would have to clear: a rules call that works must not
        let a stream that keeps answering 401 retry every few seconds for ever.

        ``used``: the token the refused request carried. When it is no longer the
        current one, this 401 is about a token already dropped (two calls were in
        flight on it): nothing is learned about the new token, so nothing is touched —
        not the new token, not the clock (review 2026-12-29)."""
        if used is not None and used != self._bearer:
            return TokenStale(f"{what}: X refused an access token already replaced")
        minted = self._bearer_minted
        self._bearer = None
        now = self._mono()
        again = self._unauth_at is not None and now - self._unauth_at < STALE_TOKEN_WINDOW_S
        self._unauth_at = now
        if minted and not again:
            return TokenStale(f"{what}: X refused the access token")
        return KeyRejected(f"{what}: unauthorized")

    async def _auth_headers(self) -> dict:
        return {"Authorization": f"Bearer {await self._token()}"}

    def _check(self, r: httpx.Response, what: str) -> Any:
        body = _json_or_text(r)
        if is_credit_problem(body):
            raise NoCredit(f"{what}: credits depleted / spend cap")
        if r.status_code == 401:
            raise self._unauthorized(what, _bearer_of(r))
        if r.status_code >= 400:
            raise HTTPFail(r.status_code, what)
        return body

    async def sync_rules(self, *, force: bool = False) -> bool:
        """Apply the desired rules if they changed (≤ once a minute unless forced).
        True when a sync ran. Raises NoKey / NoCredit / HTTPFail."""
        want = tuple(sorted(r["value"] for r in self._desired))
        if want == self._synced:
            return False
        now = self._mono()
        if not force and self._synced_at is not None and now - self._synced_at < RULE_SYNC_MIN_S:
            return False
        if self._rule_retry_at is not None and now < self._rule_retry_at and not force:
            return False
        h = await self._auth_headers()
        body = self._check(await self._http().get(RULES_URL, headers=h), "list rules")
        existing = body.get("data") if isinstance(body, dict) else None
        delete, add = diff_rules(existing or [], self._desired)
        if delete:
            self._check(await self._http().post(RULES_URL, headers=h,
                                                json={"delete": {"ids": delete}}), "delete rules")
        problems: list[str] = []
        if add:
            res = self._check(await self._http().post(RULES_URL, headers=h, json={"add": add}),
                              "add rules")
            problems = rule_add_problems(res)
        self._synced_at = now
        self._ever_synced = True
        self.rule_syncs += 1
        self.rule_problems = problems
        if problems:
            # Not all rules took (review LOW 7): don't mark synced; retry later.
            self._synced = None
            self._rule_retry_at = now + RULE_RETRY_S
            self._health.error("rules: " + "; ".join(problems)[:150])
        else:
            self._synced = want
            self._rule_retry_at = None
        return True

    def _connected(self) -> None:
        """A connection was accepted (200): every wait starts over."""
        if self._failing:
            log.info("x stream: connected again (was: %s)", self._failing)
        self._net_n = self._http_n = self._rate_n = 0
        self._hold_until, self._hold_why, self._failing = None, "", ""

    def _failed(self, what: str, wait: float) -> None:
        """Remember the wait (a restarted task honours it) and log the failure once
        per kind — an outage retries every few seconds and must not fill the log."""
        self._hold_until, self._hold_why = self._mono() + wait, what
        if what != self._failing:
            self._failing = what
            log.warning("x stream: %s — retrying (next try in %.0fs)", what, wait)

    async def _run(self, emit: Emit) -> None:
        left = (self._hold_until - self._mono()) if self._hold_until is not None else 0.0
        if left > 0:                       # restarted while waiting: finish the wait
            self._health.set("down", f"{self._hold_why} — retry in {left:.0f}s")
            await self._sleep(left)
        while True:
            if not self._have_creds():
                self._health.set("no_key", "X_API_KEY / X_API_SECRET not set")
                await self._sleep(NO_KEY_RECHECK_S)
                continue
            wait: float
            self._session_ok = False
            if not self.usage_ready() and not await self.seed_usage():
                self._health.set("down", "today's X usage not read — stream held, retrying")
                await self._sleep(USAGE_RETRY_S)
                continue
            try:
                if self.cap_reached():
                    raise CapReached()
                if not self._desired:
                    if self._ever_synced and self._synced != ():  # handles went away:
                        await self.sync_rules(force=True)          # clear our rules
                    self._health.set("off", "no X handles to follow")
                    await self._sleep(IDLE_RECHECK_S)
                    continue
                await self.sync_rules(force=not self._ever_synced)
                self._health.set("starting", "connecting")
                await self._stream(emit)
                self._connected()                    # it connected (200): backoffs reset
                if not self._desired:                # closed because the handles went
                    continue                         # away: clear our rules, go idle
                wait = NET_STEP_S
                self._health.set("down", "stream ended — reconnecting")
            except asyncio.CancelledError:
                raise
            except CapReached:
                await self.flush_usage(force=True)
                self._health.set("cap", f"daily X cap ({self._post_cap()}) reached — "
                                        "reopens next ET day")
                await self._sleep(CAP_RECHECK_S)
                continue
            except NoKey as e:
                self._health.error(str(e))
                wait = NO_KEY_RECHECK_S
                if isinstance(e, TokenStale):
                    wait = HTTP_START_S
                    self._health.set("down", f"{e} — a new one is requested "
                                             f"(retry in {wait:.0f}s)")
                elif isinstance(e, KeyRejected):
                    self._health.set("key_rejected", f"X rejected the credentials ({e}) — "
                                     "check the key and the app in the X developer console")
                else:
                    self._health.set("no_key", str(e))
            except NoCredit as e:
                self._health.set("no_credit", f"{e} — add credits in the X developer console")
                wait = NO_CREDIT_RETRY_S
            except HTTPFail as e:
                self._health.error(str(e))
                if self._session_ok:                 # it was up: start the backoff over
                    self._connected()
                if e.status == 429:
                    wait = rate_wait(self._rate_n, conn_limit=e.conn_limit, reset_at=e.reset_at,
                                     remaining=e.remaining, now=self._clock().timestamp())
                    self._rate_n += 1
                    what = ("X still holds our previous connection (429)" if e.conn_limit
                            else "X rate limit (429)")
                else:
                    wait = min(HTTP_MAX_S, HTTP_START_S * 2 ** min(self._http_n, MAX_DOUBLINGS))
                    self._http_n += 1
                    what = f"HTTP {e}"
                if e.problem:
                    what = f"{what}: {e.problem}"
                self._failed(what, wait)
                self._health.set("down", f"{what} — retry in {wait:.0f}s")
            except (httpx.TransportError, StreamError) as e:
                self._health.error(type(e).__name__)
                if self._session_ok:                 # it was up: start the backoff over
                    self._connected()
                self._net_n += 1
                wait = min(NET_MAX_S, NET_STEP_S * self._net_n)
                self._failed(type(e).__name__, wait)
                self._health.set("down", f"{type(e).__name__} — retry in {wait:.2f}s")
            except Exception as e:                                # noqa: BLE001
                self._health.error(type(e).__name__)
                if self._session_ok:
                    self._connected()
                wait = min(HTTP_MAX_S, HTTP_START_S * 2 ** min(self._http_n, MAX_DOUBLINGS))
                self._http_n += 1
                self._failed(type(e).__name__, wait)
                self._health.set("down", f"{type(e).__name__} — retry in {wait:.0f}s")
            await self._sleep(wait)

    async def _stream(self, emit: Emit) -> bool:
        """One connection. Returns when it ends (True if any line arrived)."""
        h = await self._auth_headers()
        got_any = False
        async with self._http().stream("GET", STREAM_URL, params=STREAM_PARAMS, headers=h) as r:
            if r.status_code != 200:
                raw = await r.aread()
                body = _parse_body(raw[:MAX_ERROR_BODY])
                if is_credit_problem(body):
                    raise NoCredit("stream: credits depleted / spend cap")
                if r.status_code == 401:
                    raise self._unauthorized("stream", _bearer_of(r))
                raise HTTPFail(r.status_code, "stream", problem=problem_brief(body),
                               conn_limit=r.status_code == 429 and is_conn_limit(body),
                               reset_at=_header_num(r.headers, "x-rate-limit-reset"),
                               remaining=_header_num(r.headers, "x-rate-limit-remaining"))
            self._health.connected_at = self._clock()
            self._health.set("up", f"following {len(self._handles)} handles")
            self._session_ok = True
            self._connected()                        # accepted: every wait starts over
            async for line in r.aiter_lines():
                got_any = True
                if not self._desired:
                    # handles went away mid-stream (review LOW 6): close; the run loop
                    # deletes our rules and goes idle
                    return got_any
                if tuple(sorted(x["value"] for x in self._desired)) != self._synced:
                    await self.sync_rules()          # applied to the open stream in ~20 s
                if not line.strip():
                    continue                         # keep-alive
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if "data" not in obj and obj.get("errors"):
                    if is_credit_problem(obj):
                        raise NoCredit("stream: credits depleted mid-stream")
                    raise StreamError(problem_text(obj)[:120])
                over = False
                if "data" in obj:
                    self._roll_units()
                    self.posts_today += 1            # every delivered post is billed
                    over = self.cap_reached()
                    await self.flush_usage()
                item = parse_post(obj, self._clock())
                if item is None or not self._seen.add(item.item_key):
                    if over:
                        raise CapReached()
                    continue
                self._health.item(item.heard_at)
                try:
                    await emit(item)
                except asyncio.CancelledError:
                    raise
                except Exception as e:                            # noqa: BLE001
                    log.warning("x stream: emit failed: %s", type(e).__name__)
                if over:                             # this post used the last unit
                    raise CapReached()
        return got_any


def _parse_body(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return raw.decode("utf-8", "replace")


def _json_or_text(r: httpx.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return r.text[:MAX_ERROR_BODY]
