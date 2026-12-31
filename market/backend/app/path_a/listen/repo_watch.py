"""The repo watch, live (spec "Future listeners", FL-1; owner 2026-12-27).

Round the clock, every ``repos.check_s`` seconds, for each GitHub organisation listed as
a source on the market desk (``pa_sources``: ticker ``*``, platform ``github`` — added,
paused and removed on the Listeners page like any other source):

1. list its public repositories and compare with what was seen before
   (``pa_repo_seen``): the 100 most recently pushed at a routine check, all of them
   every ``FULL_EVERY_S``. New means *first seen*: a repository can be created in
   private and opened weeks later. The first check of an organisation only remembers
   what is there — nothing is reported;
2. read each newly published one (``repos.look``: scan its names, then a verdict on each
   document the scan picked);
3. save one item per repository under the market desk (``pa_listen_items``: ticker
   ``*``, platform ``github``) with its steps, and remember the repository.

**Record only.** An item is saved and shown — on the Listeners page's repo watch block,
and in the pane of every watched ticker its verdict names. Nothing is handed to an
analyst, no alert is sent, no trade is booked, no market data is read. Because the items
live under the market desk and never under a ticker, nothing that reads a ticker's items
(the public News tab, the readiness day signal, the trial rules, the closeout's
per-ticker numbers) sees them. One reader is handed each saved item: the Bitcoin
listener (btc.py), which takes the verdicts about Bitcoin instead of reading GitHub a
second time. It places no trade and sends no alert either.

What can go wrong, and what happens:
- the memory cannot be read → nothing is checked (without it everything would look new);
- GitHub refuses or an organisation is gone → that organisation shows a fault with the
  reason, the others go on;
- the model does not answer — the scan, or the verdict on a picked document — or a
  document cannot be fetched → the repository is left unseen and tried again at the
  next check, keeping the verdicts already made (three tries, then it is recorded as an
  error). Our own holds are not tries: today's allowance used up, the day's spending
  limit, a model paused after failures, GitHub's request limit;
- a burst (dozens of repositories at once) → the newest ``repos.per_check`` are read,
  the rest are remembered and counted, not read. A few left over from earlier checks
  are not a burst: they wait their turn, oldest first;
- an item cannot be saved → it is kept and only the save is tried again;
- the memory cannot be saved → the same repositories are read again next time; items
  have a fixed id per repository, so nothing is duplicated.
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Sequence

from app.path_a.listen import repos as R
from app.path_a.listen.llm import CURRENT_ITEM, GEMINI_PAUSED, READS_UNKNOWN, REPO_SPENT
from app.path_a.listen.models import (DESK, FlowItem, RawItem, SourceRow, Step, Verdict, flow_id,
                                      item_row)
from app.path_a.listen.settings import ListenSettings, RepoSettings
from app.path_a.prompts import to_et

log = logging.getLogger("edgelane.path_a.listen.repos")

PLATFORM = "github"
#: Tries at a repository whose scan gets no answer before it is recorded as an error.
MAX_TRIES = 3
#: Stop reading new repositories when GitHub's allowance is this low.
KEEP_BACK = 5
#: An organisation's whole listing is read this often; between two of them a check reads
#: only its 100 most recently pushed repositories (one request). Without a token GitHub
#: allows 60 requests an hour, and the whole listing of the first watch list is 21.
FULL_EVERY_S = 6 * 3600.0
#: New repositories of one organisation in one check count as a burst (the newest
#: ``per_check`` read, the rest written off) only above this many times ``per_check``.
#: Fewer simply wait their turn.
BURST_OVER = 3
#: A watch with no finished check for this many check periods is failing, not "on".
STALE_CHECKS = 3
#: At most this much of a raw document is downloaded (the verdict reads 12,000 characters).
MAX_RAW_BYTES = 200_000
#: Reasons a model call was not made that are our own doing, in plain words. A read
#: stopped by one of them waits; it is not a failed try.
HOLDS = {
    REPO_SPENT: "today's AI reads for the repo watch are used up",
    READS_UNKNOWN: "how many of today's AI reads are used could not be looked up",
    "cost cap": "the day's AI spending limit is reached",
    "spend not seeded": "today's AI spending could not be read yet",
    GEMINI_PAUSED: "the AI model is paused after repeated failures",
}
#: How long after a source change the next check runs (the registry refreshes first).
NUDGE_S = 20.0
SLICE_S = 15.0
RECORDED = "Recorded only: the repo watch places no trade and sends no alert."


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: Optional[datetime]) -> Optional[str]:
    return t.isoformat() if t else None


def github_fault(status: int, token: bool, limited: bool = False) -> str:
    """Why an organisation could not be listed, in plain words. ``limited``: the answer
    was GitHub's request limit (``repos.GitHub.limits``) — a 403 can also be a refusal
    of that one thing, with requests to spare."""
    if status == 404:
        return "GitHub has no organisation by this name."
    if status == 429 or (status == 403 and limited):
        return ("GitHub's request limit is used up; it resets within the hour."
                + ("" if token else " No token is set (60 requests an hour without one)."))
    if status == 403:
        return "GitHub refused access to it (HTTP 403)."
    if status == 401:
        return "GitHub refused the token."
    if status >= 599:
        return "GitHub could not be reached."
    return f"GitHub answered HTTP {status}."


def flow_item(out: R.Outcome, now: datetime, s: RepoSettings, *, cost: float = 0.0) -> FlowItem:
    """One read repository → its item under the market desk.

    Steps: ``filter`` (the scan), one ``verdict`` per picked document, ``decision``
    (always "recorded only"). Outcome: ``noted`` when a verdict takes a side, names a
    ticker and is at least ``min_materiality``; ``weak`` when documents were judged and
    none reached that; ``dropped`` when the scan found nothing naming something traded;
    ``error`` when the scan, or every verdict, got no answer."""
    repo = out.repo
    steps: list[Step] = []
    scan = out.scan
    steps.append(Step(
        "filter", None if scan is None else bool(scan.tradable),
        (out.why or "no answer") if scan is None
        else (scan.why or ("names something traded" if scan.tradable
                           else "nothing here names something traded")),
        now, data={"documents": list(scan.documents) if scan else [], "folders": out.folders,
                   "files": out.files, "walked": out.walked, "model": out.model,
                   "created_at": _iso(repo.created_at), "description": repo.description[:300]}))
    best: Optional[tuple[R.RepoVerdict, R.DocVerdict]] = None
    judged = 0
    for d in out.docs:
        v = d.verdict
        url = f"{repo.url}/blob/{repo.branch}/{d.file}" if d.file else repo.url
        if v is None:
            steps.append(Step("verdict", None, d.note or "no answer", now,
                              data={"document": d.file or d.path, "url": url, "model": d.model}))
            continue
        judged += 1
        ok = (v.stance != "neutral" and bool(v.affected)
              and v.materiality >= float(s.min_materiality))
        steps.append(Step("verdict", ok, v.means or v.what, now, data={
            "document": d.file or d.path, "url": url, "what": v.what, "asset": v.asset,
            "stance": v.stance, "sentiment": v.sentiment, "materiality": v.materiality,
            "confidence": v.confidence, "is_new": v.is_new, "horizon": v.horizon,
            "evidence": v.evidence, "evidence_found": v.evidence_found,
            "flips_if": v.flips_if, "model": d.model,
            "tickers": [{"ticker": a.ticker, "direction": a.direction,
                         "confidence": a.confidence, "why": a.why} for a in v.affected]}))
        if ok and (best is None or v.materiality > best[0].materiality):
            best = (v, d)
    if scan is None or (out.docs and not judged):
        outcome = "error"
    elif not scan.tradable:
        outcome = "dropped"
    else:
        outcome = "noted" if best else "weak"
    steps.append(Step("decision", None, RECORDED, now))
    first = best[0] if best else next((d.verdict for d in out.docs if d.verdict), None)
    headline = first.what if first else (
        f"New repository {repo.full}" + (f": {repo.description[:160]}" if repo.description else ""))
    raw = RawItem(platform=PLATFORM, item_key=repo.full, headline=headline, heard_at=now,
                  published_at=repo.pushed_at, url=repo.url, author=repo.org)
    f = FlowItem(id=flow_id(DESK, PLATFORM, repo.full), ticker=DESK, day=to_et(now).date(),
                 item=raw, steps=steps, outcome=outcome, cost_usd=round(cost, 6))
    if best:
        v, d = best
        f.direction = v.direction
        f.verdict = Verdict(relevant=True, is_new=v.is_new, direction=v.direction,
                            sentiment=v.sentiment, materiality=v.materiality,
                            gist=v.what[:200], model=d.model, tier="gemini",
                            confidence=v.confidence)
    return f


def burst_item(org: str, names: Sequence[str], now: datetime) -> FlowItem:
    """The rest of a burst: remembered and counted, not read."""
    key = f"{org}:burst:{now:%Y%m%dT%H%M}"
    shown = ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")
    raw = RawItem(platform=PLATFORM, item_key=key, heard_at=now, author=org,
                  url=f"https://github.com/{org}",
                  headline=f"{org}: {len(names)} more new repositories at once — not read")
    return FlowItem(id=flow_id(DESK, PLATFORM, key), ticker=DESK, day=to_et(now).date(),
                    item=raw, outcome="dropped",
                    steps=[Step("filter", False, f"A burst; only the newest are read: {shown}",
                                now, data={"burst": list(names)[:100]})])


def names_ticker(row: Mapping, ticker: str) -> bool:
    """True when a saved repo item's passing verdict names ``ticker``."""
    for st in row.get("steps") or []:
        if isinstance(st, Mapping) and st.get("name") == "verdict" and st.get("ok") is True:
            for t in (st.get("data") or {}).get("tickers") or []:
                if isinstance(t, Mapping) and t.get("ticker") == ticker:
                    return True
    return False


class HttpGet:
    """``repos.Get`` over httpx: one shared client, never raises (→ status 599)."""

    def __init__(self, timeout_s: float = 25.0):
        self._timeout = timeout_s
        self._client: Any = None

    async def __call__(self, url: str, headers: Mapping[str, str]):
        import httpx
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        raw = "raw" in str(headers.get("Accept"))
        try:
            if raw:                 # a document: only its start is read, so only that is loaded
                async with self._client.stream("GET", url, headers=dict(headers)) as r:
                    got = bytearray()
                    async for chunk in r.aiter_bytes():
                        got += chunk
                        if len(got) >= MAX_RAW_BYTES:
                            break
                    return (r.status_code, bytes(got[:MAX_RAW_BYTES]).decode("utf-8", "replace"),
                            r.headers)
            r = await self._client.get(url, headers=dict(headers))
        except Exception as e:                                    # noqa: BLE001
            log.info("repo watch: GitHub request failed: %s", type(e).__name__)
            return 599, None, {}
        try:
            return r.status_code, r.json(), r.headers
        except ValueError:
            return r.status_code, None, r.headers


class RepoWatch:
    def __init__(self, *, github: R.GitHub, llm: Any, store: Any,
                 sources: Callable[[], Iterable[SourceRow]],
                 settings: Callable[[], ListenSettings], token: bool = False,
                 clock: Callable[[], datetime] = _utcnow,
                 monotonic: Callable[[], float] = _time.monotonic,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep):
        self._gh, self._llm, self._store = github, llm, store
        self._sources, self._settings = sources, settings
        self._token = bool(token)
        self._clock, self._mono, self._sleep = clock, monotonic, sleep
        self.on_saved: Optional[Callable[[FlowItem], None]] = None   # the Bitcoin listener
        self._seen: Optional[dict[str, dict]] = None        # the memory, once read
        self._items: list[dict] = []                         # recent saved items, newest first
        self._items_loaded = False
        self._tries: dict[str, int] = {}
        self._part: dict[str, R.Outcome] = {}                # an unfinished read, kept for its next try
        self._part_cost: dict[str, float] = {}               # … and what it has cost so far
        self._ready: dict[str, FlowItem] = {}                # a finished item whose save failed
        self._first: dict[str, int] = {}                     # repository → the check that first saw it
        self._burst: set[str] = set()                        # repositories written off as a burst
        self._floor: dict[str, datetime] = {}                # a cut listing's oldest creation date
        self._tick = 0
        self._hold = ""
        self.waiting_why = ""                                # why the waiting ones were not read
        self.began_at: Optional[datetime] = None             # when the loop started
        self._full_at: dict[str, float] = {}                 # organisation → its last whole listing
        self._big: set[str] = set()                          # … whose listing is cut short
        self._wake_at: Optional[float] = None
        self._cost = 0.0
        self.faults: dict[str, str] = {}                     # organisation → why it is not read
        self.notes: dict[str, str] = {}                      # organisation → a standing limitation
        self.checked_at: Optional[datetime] = None
        self.next_at: Optional[datetime] = None
        self.memory_error: Optional[str] = None
        self.last_error: Optional[str] = None
        self.waiting = 0                                     # new repositories not read yet
        self.day: Optional[date] = None                      # today's counters (ET)
        self.new_today = self.read_today = self.noted_today = 0

    # ------------------------------------------------------------------ read --

    def orgs(self) -> list[str]:
        """The organisations to watch now: the desk's GitHub sources that are on."""
        out = []
        for r in self._sources():
            if (r.ticker == DESK and r.platform == PLATFORM and r.enabled and not r.removed
                    and r.handle not in out):
                out.append(r.handle)
        return out

    def known(self, org: str) -> Optional[int]:
        """How many of the organisation's repositories are remembered (None = it has
        not been checked yet)."""
        mem = (self._seen or {}).get(org)
        return len(mem["repos"]) if mem else None

    def recent(self) -> list[dict]:
        return list(self._items)

    def notes_for(self, ticker: str) -> list[dict]:
        """The saved repo items whose verdict names this ticker, newest first."""
        t = ticker.upper()
        return [r for r in self._items if r.get("outcome") == "noted" and names_ticker(r, t)]

    def nudge(self, delay_s: float = NUDGE_S) -> None:
        """A source was added or switched: check again soon, not in half an hour."""
        self._wake_at = self._mono() + max(0.0, delay_s)

    def health(self) -> dict:
        s = self._settings().repos
        orgs = self.orgs()
        faults = [{"org": o, "text": t} for o, t in sorted(self.faults.items()) if o in orgs]
        if not s.enabled:
            state = "off"
        elif not orgs:
            state = "no sources"
        elif self.memory_error or (faults and len(faults) == len(orgs)):
            state = "failing"
        elif self.checked_at is None:
            state = "starting"
        else:
            state = "on"
        # switched on and no check finishing is not "on": say since when
        stalled = None
        ref = self.checked_at or self.began_at
        if state in ("on", "starting") and ref is not None and (
                self._clock() - ref).total_seconds() > STALE_CHECKS * float(s.check_s):
            state = "failing"
            stalled = f"No check has finished since {to_et(ref):%b %-d, %H:%M} ET."
        left = None
        fn = getattr(self._llm, "repo_calls_left", None)
        if fn is not None:
            try:
                left = fn()                           # None = not known yet
            except Exception:                                     # noqa: BLE001
                left = None
        return {"state": state, "sources": len(orgs), "checked_at": _iso(self.checked_at),
                "next_at": _iso(self.next_at), "check_s": int(s.check_s),
                "token": self._token, "github_left": self._gh.remaining,
                "calls_left": left, "calls_daily": int(s.reads_daily),
                "new_today": self.new_today, "read_today": self.read_today,
                "noted_today": self.noted_today, "waiting": self.waiting,
                "waiting_why": self.waiting_why if self.waiting else "", "stalled": stalled,
                "faults": faults, "memory_error": self.memory_error,
                "notes": [{"org": o, "text": t} for o, t in sorted(self.notes.items())
                          if o in orgs],
                "last_error": self.last_error, "known": {o: self.known(o) for o in orgs}}

    # ----------------------------------------------------------------- write --

    def _roll(self, now: datetime) -> None:
        today = to_et(now).date()
        if self.day != today:
            self.day = today
            self.new_today = self.read_today = self.noted_today = 0

    async def _ask(self, system: str, user: str, schema: dict, stage: str
                   ) -> tuple[Optional[dict], str, str]:
        data, model, err, cost = await self._llm.repo_json(
            system, user, schema, stage=stage, main=(stage == "repo_verdict"))
        self._cost += float(cost or 0.0)
        if err in HOLDS and not self._hold:
            self._hold = HOLDS[err]
        return data, model or "", err or ""

    async def _save(self, f: FlowItem) -> bool:
        ok = bool(await self._store.save_item(f))
        if not ok:
            self.last_error = "an item could not be saved"
            return False
        row = item_row(f)
        self._items = [row] + [r for r in self._items if r.get("id") != row["id"]]
        if self.on_saved is not None:
            try:
                self.on_saved(f)
            except Exception as e:                                # noqa: BLE001
                log.warning("repo watch: on_saved failed: %s", type(e).__name__)
        return True

    def _trim(self, now: datetime, days: int) -> None:
        since = (to_et(now).date() - timedelta(days=days)).isoformat()
        self._items = [r for r in self._items if str(r.get("day") or "") >= since]

    async def check(self) -> None:
        """One pass over every watched organisation."""
        s = self._settings().repos
        now = self._clock()
        self._roll(now)
        if self._seen is None:
            seen = await self._store.repo_seen()
            if seen is None:
                self.memory_error = ("What was seen before could not be read, so nothing is "
                                     "checked (everything would look new).")
                return
            self._seen = seen
        self.memory_error = None
        self.last_error = None                      # it describes the latest check only
        self.waiting_why = ""
        self._tick += 1
        if not self._items_loaded:
            rows = await self._store.repo_items(to_et(now).date() - timedelta(days=s.show_days))
            if rows is not None:
                known = {r.get("id") for r in self._items}
                self._items += [r for r in rows if isinstance(r, dict) and r.get("id") not in known]
                self._items.sort(key=lambda r: str(r.get("heard_at") or ""), reverse=True)
                self._items_loaded = True
        self._trim(now, s.show_days)
        orgs = self.orgs()
        for box in (self.faults, self.notes):
            for o in [o for o in box if o not in orgs]:
                del box[o]
        await self._llm.repo_ready()                # today's count, for the page too
        waiting = 0
        for org in orgs:
            try:
                waiting += await self._check_org(org, s)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self.faults[org] = f"The check failed ({type(e).__name__})."
                log.warning("repo watch: %s failed: %s", org, type(e).__name__)
        self.waiting = waiting
        self.checked_at = self._clock()

    async def _check_org(self, org: str, s: RepoSettings) -> int:
        """→ how many new repositories are left unread (to be tried again)."""
        assert self._seen is not None
        mem = self._seen.get(org)
        # The whole listing at an organisation's first sight, at the first check after a
        # start, and every FULL_EVERY_S: it finds a repository opened without a fresh
        # push. In between, the 100 most recently pushed.
        last_full = self._full_at.get(org)
        # With a token there is room for the whole listing at every check.
        floor: Optional[datetime] = None
        limits_before = R.limits(self._gh)
        if (self._token or mem is None or last_full is None
                or self._mono() - last_full >= FULL_EVERY_S):
            status, rows, complete = await self._gh.org_all_repos(org)
            if status == 200:
                self._full_at[org] = self._mono()
                (self._big.discard if complete else self._big.add)(org)
                made = [r.created_at for r in (R.parse_repo(org, x) for x in rows
                                               if isinstance(x, Mapping)) if r and r.created_at]
                if not complete and made:
                    # A cut listing: when one of the newest is deleted, an older one
                    # slides into it. It is older than the last floor, so it is not new
                    # — and the floor never moves back. (The floor is in memory: after
                    # a restart the first cut listing has none to compare with.)
                    floor = self._floor.get(org)
                    self._floor[org] = max(floor, min(made)) if floor else min(made)
                else:
                    self._floor.pop(org, None)
        else:
            status, rows = await self._gh.org_recent(org)
            # A cut listing holds the newest by creation only. An older repository that
            # is merely active would look new in a list sorted by push: it is not.
            floor = self._floor.get(org) if org in self._big else None
        if status != 200:
            self.faults[org] = github_fault(status, self._token,
                                            R.limits(self._gh) > limits_before)
            return 0
        owner = next((r.owner_id for r in (R.parse_repo(org, x) for x in rows
                                           if isinstance(x, Mapping)) if r and r.owner_id), None)
        if mem is None:
            # first sight: everything there now is known; nothing is reported
            names = {r.name for r in R.newly_listed(rows, org)}
            if not await self._store.save_repo_seen(org, owner, names):
                self.faults[org] = "What is there now could not be saved; it is tried again."
                return 0
            self._seen[org] = {"owner_id": owner, "repos": names}
            self._listed_ok(org)
            return 0
        pinned = mem.get("owner_id")
        if pinned and owner and int(pinned) != int(owner):
            self.faults[org] = ("This name now belongs to a different GitHub account than "
                                "the one first seen, so it is not read.")
            return 0
        self._listed_ok(org)
        new = R.newly_listed(rows, org, known=mem["repos"], owner_id=pinned or owner,
                             created_since=floor)
        if not new:
            return 0
        done: list[str] = [r.name for r in new if r.skip]   # forks, mirrors …: never read
        skipped = len(done)
        todo = [r for r in new if not r.skip]
        cap = max(1, int(s.per_check))
        for r in todo:
            self._first.setdefault(r.full, self._tick)
        # A burst is many arriving together; what is left over from earlier checks (an
        # outage, a used-up allowance) is a queue, read oldest first.
        fresh = [r for r in todo if self._first[r.full] == self._tick]
        if len(fresh) > cap * BURST_OVER:
            self._burst.update(r.full for r in fresh[cap:])
        burst = [r for r in todo if r.full in self._burst]
        queue = sorted((r for r in todo if r.full not in self._burst),
                       key=lambda r: self._first[r.full])
        left = len(queue[cap:])
        stop = ""                                   # our own hold: nothing more is read now
        for repo in queue[:cap]:
            if not stop and self._gh.remaining is not None and self._gh.remaining <= KEEP_BACK:
                stop = self.faults[org] = github_fault(403, self._token, True)
            if stop:
                left += 1
                continue
            f = self._ready.get(repo.full)
            if f is None:
                out, hold = await self._look(repo)
                if out.state == "not read":
                    self._forget(repo.full)
                    done.append(repo.name)          # nothing in it to read
                    continue
                if out.unfinished:
                    if hold:                        # not a failed try
                        stop, left = hold, left + 1
                        if out.limited:
                            self.faults[org] = hold
                        continue
                    n = self._tries.get(repo.full, 0) + 1
                    self._tries[repo.full] = n
                    if n < MAX_TRIES:
                        self.waiting_why = self.waiting_why or (
                            f"no answer yet ({out.waiting_for})" if out.waiting_for
                            else "no answer yet")
                        left += 1
                        continue
                f = flow_item(out, self._clock(), s, cost=self._part_cost.get(repo.full, 0.0))
                self._ready[repo.full] = f          # a failed save does not pay again
            if not await self._save(f):
                left += 1
                continue
            self._forget(repo.full)
            done.append(repo.name)
            self.read_today += 1
            self.noted_today += 1 if f.outcome == "noted" else 0
        if burst:
            names = [r.name for r in burst]
            if not stop and await self._save(burst_item(org, names, self._clock())):
                done += names
                for r in burst:
                    self._forget(r.full)
            else:
                left += len(burst)
        if stop:
            self.waiting_why = self.waiting_why or stop
        if done:
            self.new_today += len(done) - skipped
            names = set(mem["repos"]) | set(done)
            if await self._store.save_repo_seen(org, pinned or owner, names):
                mem["repos"] = names
                if pinned is None and owner is not None:
                    mem["owner_id"] = owner
            else:
                self.last_error = f"{org}: what was read could not be remembered"
        return left

    def _listed_ok(self, org: str) -> None:
        """The organisation was listed: no fault. One too big to list whole is read all
        the same; it carries a standing note, which is not a fault."""
        self.faults.pop(org, None)
        if org in self._big:
            self.notes[org] = (f"It has more than {R.MAX_PAGES * 100} repositories: one "
                               "newly opened is seen only if it is among the newest "
                               "created, or was created since the watch began.")
        else:
            self.notes.pop(org, None)

    def _forget(self, full: str) -> None:
        """A repository is dealt with: drop what was kept for its next try."""
        for box in (self._tries, self._part, self._part_cost, self._ready, self._first):
            box.pop(full, None)
        self._burst.discard(full)

    async def _look(self, repo: R.Repo) -> tuple[R.Outcome, str]:
        """``repos.look`` with this repository's calls tied to its item (the page's
        "LLM calls" view) → (the outcome, why it was held — "" when it was not). An
        unfinished outcome is kept, with its cost so far, and handed back at the next
        try, so the scan and the verdicts already made are not done again."""
        self._cost, self._hold = 0.0, ""
        token = CURRENT_ITEM.set(flow_id(DESK, PLATFORM, repo.full))
        try:
            out = await R.look(self._gh, self._ask, repo, self._part.get(repo.full))
        finally:
            CURRENT_ITEM.reset(token)
        self._part_cost[repo.full] = self._part_cost.get(repo.full, 0.0) + self._cost
        if out.unfinished and out.state == "read":
            self._part[repo.full] = out
        else:
            self._part.pop(repo.full, None)
        hold = self._hold or (github_fault(403, self._token, True) if out.limited else "")
        return out, hold

    async def run(self) -> None:
        """Check, wait, check — until cancelled. Never raises otherwise."""
        # A start may follow a time when another process held the lease and ran the
        # watch: what it saw is in the table, not in this memory. Read it again.
        self._seen = None
        self._items_loaded = False
        self._full_at.clear()
        self.began_at = self._clock()
        while True:
            try:
                if self._settings().repos.enabled:
                    await self.check()
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001
                self.last_error = f"the check failed ({type(e).__name__})"
                log.warning("repo watch: check failed: %s", type(e).__name__)
            wait = float(self._settings().repos.check_s)
            self.next_at = self._clock() + timedelta(seconds=wait)
            end = self._mono() + wait
            while self._mono() < end:
                if self._wake_at is not None and self._mono() >= self._wake_at:
                    break                           # a source changed: check now
                await self._sleep(min(SLICE_S, max(0.05, end - self._mono())))
            self._wake_at = None


def build_repo_watch(app_settings: Any, llm: Any, store: Any,
                     sources: Callable[[], Iterable[SourceRow]],
                     settings: Callable[[], ListenSettings]) -> RepoWatch:
    """The live watch. The token is optional (``GITHUB_TOKEN`` in the market config):
    public data needs none, but without one GitHub allows 60 requests an hour."""
    token = str(getattr(app_settings, "github_token", "") or "")
    return RepoWatch(github=R.GitHub(HttpGet(), token), llm=llm, store=store,
                     sources=sources, settings=settings, token=bool(token))
