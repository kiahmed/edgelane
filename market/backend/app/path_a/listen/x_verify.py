"""X handle check before an auto row becomes a stream rule (review MED 4a, spec §18.2).

The source map is an LLM, and the desk seeds are typed by hand, so an auto X
row may name an impersonator, a dead account, or a parody. Every post a rule
matches is billed, so nothing unchecked goes into the stream.

One batched user lookup (``GET /2/users/by``, ≤ 100 names, app bearer) per
check run. A handle passes when:

- it exists and is not protected, and
- ``verified_type`` is ``business`` or ``government`` — or it has at least
  ``MIN_FOLLOWERS`` followers (a paid blue check alone proves nothing), and
- its name and bio don't call it a parody / fan / unofficial / satire account,
  or "not affiliated" (every row, the desk's globals too), and
- for rows that claim to BE the company or one of its people, the account's
  name or bio names the company (one of its aliases, case-insensitive). Every
  label counts as such a claim — company / CEO / executive / IR, a missing or
  unknown label — except reporter / analyst / journalist (they are not the
  company). With no aliases to match, the claim can't be confirmed: it fails.

A row that fails is kept but disabled, with the reason in its note. A row that
passes gets a ``[x:ok <date> …]`` mark in its note. Results are cached per
handle for ``CACHE_DAYS`` (memory, and the note mark across restarts). Manual
rows are never checked: the owner typed them. Each looked-up name counts toward
the X daily cap (the listener's ``lookup_users`` charges it).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Sequence

from app.path_a.listen.models import DESK, SourceRow

log = logging.getLogger("edgelane.path_a.listen.x_verify")

MIN_FOLLOWERS = 5000
CACHE_DAYS = 7
BATCH = 100
TRUSTED_TYPES = frozenset({"business", "government"})
#: Labels that claim the account IS the company or one of its people.
IDENTITY_RE = re.compile(
    r"\b(company|official|corporate|ceo|cfo|coo|cto|chief|exec\w*|president|chair\w*|"
    r"founder|ir|investor[s]?)\b", re.I)
#: Labels that are NOT the company (no name/bio match needed).
NOT_IDENTITY_RE = re.compile(r"\b(reporter|analyst|journalist|correspondent|editor|writer)s?\b",
                             re.I)
#: Self-declared non-official accounts.
PARODY_RE = re.compile(r"\b(parody|fan|fans|fanpage|fan account|unofficial|satire|satirical)\b"
                       r"|not\s+affiliated", re.I)
MARK_RE = re.compile(r"\[x:(ok|no) (\d{4}-\d{2}-\d{2})[^\]]*\]")

Lookup = Callable[[Sequence[str]], Awaitable[Optional[Mapping[str, Optional[dict]]]]]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def read_mark(note: Optional[str]) -> Optional[tuple[str, date]]:
    """The newest check mark in a row note → (status "ok" | "no", day), else None."""
    m = MARK_RE.search(note or "")
    if not m:
        return None
    try:
        return m.group(1), date.fromisoformat(m.group(2))
    except ValueError:
        return None


def with_mark(note: Optional[str], status: str, day: date, detail: str) -> str:
    """The note with its check mark replaced (other text kept)."""
    rest = MARK_RE.sub("", note or "").strip()
    detail = " ".join(str(detail).replace("]", ")").split())[:120]
    mark = f"[x:{status} {day.isoformat()} {detail}]"
    return f"{mark} {rest}".strip()[:500]


def is_identity_label(label: Optional[str]) -> bool:
    """True unless the label says reporter / analyst / journalist (missing or unknown
    labels claim to be the company — fail closed)."""
    if IDENTITY_RE.search(label or ""):
        return True
    return not NOT_IDENTITY_RE.search(label or "")


def _names_match(user: Mapping[str, Any], aliases: Iterable[str]) -> bool:
    hay = " ".join(str(user.get(k) or "") for k in ("name", "description", "username")).lower()
    for a in aliases:
        a = " ".join(str(a or "").lower().split())
        if len(a) < 2:
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])", hay):
            return True
    return False


def _strong_aliases(aliases: Iterable[str]) -> list[str]:
    """Aliases that can confirm identity alone: multi-word names ("Rocket Lab") and
    distinctive single words ("CoreWeave", "KLA"). An everyday word ("Strategy",
    "Target") can't — a marketing account saying "strategy tips" is not MSTR."""
    from app.path_a.listen.names import distinctive
    out = []
    for a in aliases:
        a = " ".join(str(a or "").split())
        if len(a) >= 2 and (" " in a or distinctive(a)):
            out.append(a)
    return out


def _cashtag(user: Mapping[str, Any], ticker: Optional[str]) -> bool:
    t = str(ticker or "").strip().upper()
    if not t or t == "*":
        return False
    hay = f"{user.get('name') or ''} {user.get('description') or ''}"
    return re.search(r"\$" + re.escape(t) + r"(?![A-Za-z0-9])", hay, re.IGNORECASE) is not None


def judge_user(user: Optional[Mapping[str, Any]], *, label: Optional[str] = None,
               aliases: Sequence[str] = (), check_identity: bool = True,
               ticker: Optional[str] = None) -> tuple[bool, str]:
    """One looked-up account against one row → (ok, reason)."""
    if not user:
        return False, "not found or suspended"
    if user.get("protected"):
        return False, "protected account"
    vt = str(user.get("verified_type") or "none").lower()
    try:
        followers = int(((user.get("public_metrics") or {}).get("followers_count")) or 0)
    except (TypeError, ValueError):
        followers = 0
    if vt not in TRUSTED_TYPES and followers < MIN_FOLLOWERS:
        return False, f"{vt} check, {followers} followers < {MIN_FOLLOWERS}"
    who = f"{user.get('name') or ''} {user.get('description') or ''}"
    if PARODY_RE.search(who):
        return False, "parody / fan / unofficial account"
    if check_identity and is_identity_label(label):
        names = _strong_aliases(aliases)
        # An org-verified account (business / government — not a bought blue check)
        # whose display NAME carries the company name is the company, even for a
        # one-word name ("Tesla"). Only the name counts, never the bio.
        if vt in TRUSTED_TYPES:
            nm = {"name": user.get("name") or ""}
            weak = [a for a in aliases if len(" ".join(str(a or "").split())) >= 2]
            if weak and _names_match(nm, weak):
                return True, f"{vt}, {followers} followers"
        if not names and not ticker:
            return False, "can't confirm company (no aliases to match)"
        if not (_cashtag(user, ticker) or (names and _names_match(user, names))):
            if not names:
                return False, "can't confirm company (no distinctive name or cashtag)"
            return False, f"name/bio doesn't name {names[0]}"
    return True, f"{vt}, {followers} followers"


@dataclass
class Check:
    user: Optional[dict]
    at: datetime


class HandleVerifier:
    def __init__(self, lookup: Lookup, store: Any, *,
                 clock: Callable[[], datetime] = _utcnow, cache_days: float = CACHE_DAYS,
                 reason: Callable[[], Optional[str]] = lambda: None):
        self._lookup = lookup
        self._reason = reason            # why the lookup gave nothing (cap vs API error)
        self.store = store
        self._clock = clock
        self.cache_days = cache_days
        self._cache: dict[str, Check] = {}
        self.checked = 0
        self.rejected = 0
        self.last_error: Optional[str] = None

    def _fresh(self, at: datetime | date) -> bool:
        now = self._clock()
        if isinstance(at, datetime):
            return now - at < timedelta(days=self.cache_days)
        return (now.date() - at).days < self.cache_days

    def split(self, sources: Sequence[SourceRow]) -> tuple[list[SourceRow], list[SourceRow]]:
        """→ (rows usable now, auto X rows that need a (re)check).

        Usable: every non-X row, manual X rows, and auto X rows with an ok mark (a
        stale ok stays usable while it is re-checked). An enabled row with a "no"
        mark was re-enabled by the owner: usable, never re-checked. Unchecked auto
        X rows wait for their check."""
        usable: list[SourceRow] = []
        pending: list[SourceRow] = []
        for s in sources:
            if s.platform != "x" or s.origin == "manual":
                usable.append(s)
                continue
            mark = read_mark(s.note)
            if mark is None:
                pending.append(s)
            elif mark[0] == "no":
                usable.append(s)
            else:
                usable.append(s)
                if not self._fresh(mark[1]):
                    pending.append(s)
        return usable, pending

    async def verify(self, rows: Sequence[SourceRow],
                     aliases_for: Callable[[str], Sequence[str]] = lambda t: (),
                     keep_going: Callable[[], bool] = lambda: True) -> dict:
        """Look up the rows' handles (cache first, ≤ 100 a call), judge each row and
        record the result on it. Never raises. → {"checked", "rejected", "stopped"}."""
        out = {"checked": 0, "rejected": 0, "stopped": None}
        try:
            handles = sorted({s.handle.strip().lstrip("@").lower() for s in rows})
            need = [h for h in handles
                    if h not in self._cache or not self._fresh(self._cache[h].at)]
            for i in range(0, len(need), BATCH):
                if not keep_going():
                    out["stopped"] = "lease / switch"
                    break
                got = await self._lookup(need[i:i + BATCH])
                if got is None:
                    try:
                        why = self._reason()
                    except Exception:                             # noqa: BLE001
                        why = None
                    out["stopped"] = why or "X lookup gave nothing (no reason reported)"
                    self.last_error = out["stopped"]
                    break
                self.last_error = None
                now = self._clock()
                for h in need[i:i + BATCH]:
                    self._cache[h] = Check(user=got.get(h), at=now)
            day = self._clock().date()
            for s in rows:
                h = s.handle.strip().lstrip("@").lower()
                c = self._cache.get(h)
                if c is None:
                    continue
                aliases = [] if s.ticker == DESK else list(aliases_for(s.ticker) or ())
                ok, why = judge_user(c.user, label=s.label, aliases=aliases, ticker=s.ticker,
                                     check_identity=s.ticker != DESK)
                out["checked"] += 1
                self.checked += 1
                if not ok:
                    out["rejected"] += 1
                    self.rejected += 1
                    log.info("path_a.listen x check: %s @%s rejected (%s)", s.ticker, h, why)
                await self._record(s, ok, why, day)
        except Exception as e:                                    # noqa: BLE001
            self.last_error = type(e).__name__
            log.warning("path_a.listen x check failed: %s", type(e).__name__)
        return out

    async def _record(self, s: SourceRow, ok: bool, why: str, day: date) -> None:
        fn = getattr(self.store, "set_source_check", None)
        if fn is None:
            return
        try:
            await fn(s.ticker, s.platform, s.handle,
                     note=with_mark(s.note, "ok" if ok else "no", day, why),
                     enabled=None if ok else False)
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen x check: save failed: %s", type(e).__name__)

    def health(self) -> dict:
        return {"checked": self.checked, "rejected": self.rejected,
                "cached": len(self._cache), "last_error": self.last_error}
