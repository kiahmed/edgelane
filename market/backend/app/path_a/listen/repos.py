"""Repo watch — what a short list of organisations publish on GitHub (spec "Future
listeners", FL-1). The parts that need no engine: what counts as newly published, what
the model is shown, and the checks on what it answers.

Why it reads what it reads (checked against the case that prompted it, 2026-12-27): a
lab published 223 folders of research notes in one commit titled "Initial release", with
no description and a readme that named no asset. The signal was in the folder names and
in the first lines of two notes. So a repository is read in two steps:

1. **scan** (the cheap model) — name, description, the start of the readme and the
   *names* of its folders and files: which names point at something traded. It picks;
   it does not judge (asked "is this repository tradable?" the models said no to the
   very case above);
2. **verdict** (the main model, once per picked document) — the document itself: what
   was published, what it means, bullish / bearish / neutral for the asset it concerns,
   how much it matters, and which US-listed tickers are most exposed. The same demand
   as a company headline's verdict (owner, 2026-12-27: "the prompt has to be specific
   … we should demand"). The phrase it quotes as evidence is checked against the text.

A big repository's full listing is cut short by GitHub (the first dry run saw 2 of those
223 folders and missed the case entirely), so a cut listing is replaced by a walk of the
top two levels, and a picked folder's own files are listed only when it is picked.

Everything fetched is text written by strangers. It is fenced as data in every prompt,
and every answer is checked here: a document the scan names must exist in the tree, an
ticker must look like one, numbers are clamped, a quote that is not in the text is
marked as such.

Nothing here trades, books or reads market data. The round-the-clock watch that uses it
is ``repo_watch.py``; the dry run is ``tools/path_a_repo_watch.py``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote

from app.path_a.listen import prompts
from app.path_a.listen.etfs import SECTOR_ETFS

API = "https://api.github.com"
#: A generic client name: GitHub requires one, and it must not identify the owner.
USER_AGENT = "repo-watch"

README_CHARS = 1500
#: How much of a picked document the verdict is given.
DOC_CHARS = 12000
MAX_NAMES = 400
MAX_DOCS = 3
MAX_AFFECTED = 5
NAME_DEPTH = 2
#: Listing pages of 100 read per organisation; beyond that it is too big to watch whole.
MAX_PAGES = 10
#: When the full listing is cut short: how many top-level folders are opened.
MAX_TOP_FOLDERS = 10

#: What a scan may pick to be read. Anything else (code, data, images) is never read.
DOC_SUFFIXES = (".md", ".markdown", ".txt", ".rst", ".tex", ".mediawiki", ".adoc")
#: Tried in order when the scan picks a folder.
FOLDER_DOCS = ("README.md", "readme.md", "README.rst", "README.txt", "index.md")

STANCES = ("bullish", "bearish", "neutral")
HORIZONS = ("hours", "days", "weeks")

_TICKER = re.compile(r"^[A-Z]{1,5}$")
_ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .&/+-]{0,39}$")

#: GET → (status, parsed body or text, response headers). Injected so tests and the dry
#: run's disk cache need no network.
Get = Callable[[str, Mapping[str, str]], Awaitable[tuple[int, Any, Mapping[str, str]]]]


@dataclass(frozen=True)
class Repo:
    """One repository as the organisation's listing gives it."""
    org: str
    name: str
    owner_id: int
    created_at: Optional[datetime]
    pushed_at: Optional[datetime]
    description: str
    branch: str
    url: str
    skip: str = ""                 # why it is never read ("fork", "archived", …), or ""

    @property
    def full(self) -> str:
        return f"{self.org}/{self.name}"


@dataclass
class Scan:
    """Step 1's answer, after the checks."""
    tradable: bool
    why: str
    documents: list[str] = field(default_factory=list)     # picked paths, all in the tree


@dataclass(frozen=True)
class Affected:
    ticker: str                    # a US-listed stock or ETF
    direction: str                 # "up" | "down"
    confidence: float              # 0–1
    why: str


@dataclass
class RepoVerdict:
    """Step 2's answer, after the checks."""
    what: str                      # what was published, and by whom
    means: str                     # the conclusion, and why it matters to holders
    stance: str                    # one of STANCES, for the main asset
    sentiment: float               # −1 … 1
    materiality: float             # 0–1: how much it should move the asset if widely read
    confidence: float              # 0–1
    is_new: bool                   # False = it only repeats what is already public
    asset: str                     # the main asset in plain words ("bitcoin"), or ""
    affected: list[Affected]
    horizon: str
    evidence: str                  # the phrase it quoted for its stance
    evidence_found: bool           # that phrase is in the text it was given
    flips_if: str

    @property
    def direction(self) -> str:
        return {"bullish": "up", "bearish": "down"}.get(self.stance, "none")


# ------------------------------------------------------------------ listing --

def _when(v: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def parse_repo(org: str, row: Mapping) -> Optional[Repo]:
    """One row of ``GET /orgs/{org}/repos``. None when it is not a repository row."""
    name = row.get("name")
    owner = row.get("owner") or {}
    if not isinstance(name, str) or not name or not isinstance(owner, Mapping):
        return None
    skip = ""
    if row.get("fork"):
        skip = "fork"
    elif row.get("mirror_url"):
        skip = "mirror"
    elif row.get("archived"):
        skip = "archived"
    elif row.get("is_template"):
        skip = "template"
    elif row.get("private"):
        skip = "private"                  # never expected from a public listing
    try:
        owner_id = int(owner.get("id"))
    except (TypeError, ValueError):
        owner_id = 0
    return Repo(org=org, name=name, owner_id=owner_id,
                created_at=_when(row.get("created_at")), pushed_at=_when(row.get("pushed_at")),
                description=str(row.get("description") or ""),
                branch=str(row.get("default_branch") or "main"),
                url=str(row.get("html_url") or f"https://github.com/{org}/{name}"), skip=skip)


def newly_listed(rows: Iterable[Mapping], org: str, *, known: Optional[set[str]] = None,
                 created_since: Optional[datetime] = None,
                 owner_id: Optional[int] = None) -> list[Repo]:
    """The repositories of a listing that count as newly published.

    The live watch passes ``known`` (names seen before): new means *first seen*, because
    a repository can be created in private and opened weeks later — its creation date
    says nothing about when it appeared. The dry run has no memory, so it passes
    ``created_since`` instead, which is the best a look backwards can do.

    ``owner_id`` pins the organisation: a row owned by anyone else is dropped, so a
    look-alike name can never be read as the watched one.
    """
    out = []
    for row in rows:
        r = parse_repo(org, row) if isinstance(row, Mapping) else None
        if r is None:
            continue
        if owner_id is not None and r.owner_id != owner_id:
            continue
        if known is not None and r.name in known:
            continue
        if created_since is not None and (r.created_at is None or r.created_at < created_since):
            continue
        out.append(r)
    return out


# --------------------------------------------------------------------- tree --

def tree_paths(tree: Any) -> tuple[list[str], list[str], bool]:
    """``GET …/git/trees/{branch}?recursive=1`` → (folders, files, truncated)."""
    if not isinstance(tree, Mapping):
        return [], [], False
    dirs, files = [], []
    for e in tree.get("tree") or []:
        if not isinstance(e, Mapping) or not isinstance(e.get("path"), str):
            continue
        (dirs if e.get("type") == "tree" else files).append(e["path"])
    return dirs, files, bool(tree.get("truncated"))


def shown_names(dirs: Sequence[str], files: Sequence[str], *, depth: int = NAME_DEPTH,
                cap: int = MAX_NAMES) -> list[str]:
    """What the scan is shown of the tree: folders (with a trailing /) and documents down
    to ``depth`` levels, shallowest first, capped. Code and data files are left out —
    they are never read, and their names would crowd out the documents."""
    rows = [(p.count("/"), p + "/") for p in dirs if p.count("/") < depth]
    rows += [(p.count("/"), p) for p in files
             if p.count("/") < depth and p.lower().endswith(DOC_SUFFIXES)]
    rows.sort()
    return [p for _, p in rows[:cap]]


def picked(path: Any, dirs: Sequence[str], files: Sequence[str]) -> Optional[str]:
    """A path the scan picked, as it is in the tree — a folder, or a document. None for
    anything else: the model may only pick from what it was shown."""
    p = str(path or "").strip().strip("/") if isinstance(path, str) else ""
    if not p or ".." in p.split("/"):
        return None
    if p in set(files):
        return p if p.lower().endswith(DOC_SUFFIXES) else None
    return p if p in set(dirs) else None


def resolve_document(path: str, dirs: Sequence[str], files: Sequence[str]) -> Optional[str]:
    """The file to read for a picked path: the file itself when it is a document, a
    folder's readme (else its first document) when it is a folder. None when the path is
    not in the tree, or the folder holds no document that is known."""
    p = picked(path, dirs, files)
    if p is None:
        return None
    fileset = set(files)
    if p in fileset:
        return p
    for name in FOLDER_DOCS:
        if f"{p}/{name}" in fileset:
            return f"{p}/{name}"
    inside = sorted(f for f in files
                    if f.startswith(p + "/") and f.count("/") == p.count("/") + 1
                    and f.lower().endswith(DOC_SUFFIXES))
    return inside[0] if inside else None


# ------------------------------------------------------------------ prompts --

SCAN_SCHEMA = {
    "type": "object",
    "properties": {
        "tradable": {"type": "boolean"},
        "why": {"type": "string"},
        "documents": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["tradable", "why", "documents"],
}

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "what": {"type": "string"}, "means": {"type": "string"},
        "stance": {"type": "string", "enum": list(STANCES)},
        "sentiment": {"type": "number"}, "materiality": {"type": "number"},
        "confidence": {"type": "number"}, "is_new": {"type": "boolean"},
        "asset": {"type": "string"}, "evidence": {"type": "string"},
        "affected": {"type": "array", "items": {"type": "object", "properties": {
            "ticker": {"type": "string"},
            "direction": {"type": "string", "enum": ["up", "down"]},
            "confidence": {"type": "number"}, "why": {"type": "string"}}}},
        "horizon": {"type": "string", "enum": list(HORIZONS)},
        "flips_if": {"type": "string"},
    },
    "required": ["what", "means", "stance", "sentiment", "materiality", "confidence",
                 "affected"],
}

_SCAN_SYSTEM = (
    "You screen newly published GitHub repositories for a markets desk. Your job is to "
    "find the documents worth reading, not to judge the repository as a whole.\n"
    "Go through EVERY name in the list, one by one. Pick a name when it mentions "
    "something that is traded, or something a traded thing depends on: a listed company "
    "or one of its products, a crypto asset or blockchain (bitcoin, ethereum, zcash and "
    "the like), a chip or model maker, a market, a law or regulator. A repository of "
    "general research notes or code still counts when just one of its folders names "
    "such a thing — that one folder is the answer. The readme and description count "
    "the same way.\n"
    "\"tradable\" is true when you picked at least one name, or the readme or "
    "description itself makes a claim about something traded. It is false for a tool, "
    "library, sample, benchmark or mirror that names no such thing.\n"
    + prompts.DATA_NOTE + "\n"
    "Answer with JSON only: {\"tradable\": true|false, \"why\": one short sentence, "
    "\"documents\": up to " + str(MAX_DOCS) + " names copied exactly from the list — "
    "the ones that most directly name something traded; [] when tradable is false}.")

_VERDICT_SYSTEM = (
    "You are the final judge on a markets desk. A well-known organisation has just "
    "published the document below on GitHub, and nobody has reported on it yet. Decide "
    "what it is, what it means, and how the market for the asset it concerns is most "
    "likely to take it once it is widely read.\n"
    "Judge it the way a trader judges company news: who published it and their "
    "standing, what they conclude overall, and whether that removes a fear or adds one. "
    "A technical review that finds a design sound, or shows a credible path past a "
    "known threat, is bullish for that asset even when it lists open problems; one "
    "whose main finding is a break or an unfixable flaw is bearish. A new product or "
    "model is bullish for its maker and bearish for the listed companies it competes "
    "with. Commit to a stance: \"neutral\" is only for a document that makes no "
    "finding and announces nothing — code samples, tools, documentation, routine "
    "releases — and then materiality is near 0 and \"affected\" is [].\n"
    + prompts.DATA_NOTE + "\n"
    "Answer with JSON only:\n"
    "{\"what\": one sentence — what was published and by whom,\n"
    " \"means\": one or two sentences — the conclusion and why it matters to holders,\n"
    " \"asset\": the main asset it concerns in plain words (\"bitcoin\", \"nvidia\", "
    "\"semiconductors\"), or \"\" when none,\n"
    " \"stance\": \"bullish\"|\"bearish\"|\"neutral\" for that asset, "
    "\"sentiment\": -1 to 1,\n"
    " \"materiality\": 0-1 — how much it should move the asset if widely read, "
    "\"confidence\": 0-1,\n"
    " \"is_new\": false when it only repeats what is already public,\n"
    " \"evidence\": the one phrase of the document that most supports your stance, "
    "copied exactly,\n"
    " \"affected\": up to " + str(MAX_AFFECTED) + " US-listed stocks or ETFs most "
    "exposed, most exposed first, each {\"ticker\": its US ticker symbol, "
    "\"direction\": \"up\"|\"down\", \"confidence\": 0-1, \"why\": a few words} "
    "— use the listed fund or company that stands for an asset that is not itself a "
    "US ticker,\n"
    " \"horizon\": \"hours\"|\"days\"|\"weeks\", "
    "\"flips_if\": what would reverse the stance}.")


def scan_prompt(repo: Repo, readme: str, names: Sequence[str]) -> tuple[str, str]:
    """→ (system, user) for step 1."""
    clip = prompts._clip
    user = "\n".join([
        f"organisation: {clip(prompts._defang(repo.org), 60)}",
        "repository (untrusted): " + prompts.fence(clip(repo.name, 100)),
        "description (untrusted): " + prompts.fence(clip(repo.description, 300) or "(none)"),
        "start of the readme (untrusted):",
        prompts.fence((readme or "(no readme)")[:README_CHARS]),
        f"names of its folders and documents ({len(names)} shown, untrusted):",
        prompts.fence("\n".join(n[:160] for n in names) or "(none)"),
    ])
    return _SCAN_SYSTEM, user


def verdict_prompt(repo: Repo, path: str, text: str) -> tuple[str, str]:
    """→ (system, user) for step 2."""
    clip = prompts._clip
    user = "\n".join([
        f"organisation: {clip(prompts._defang(repo.org), 60)}",
        "repository (untrusted): " + prompts.fence(clip(repo.name, 100)),
        "document (untrusted): " + prompts.fence(clip(path, 200)),
        "the document (untrusted):",
        prompts.fence((text or "")[:DOC_CHARS]),
    ])
    return _VERDICT_SYSTEM, user


# ------------------------------------------------------------------- checks --

def parse_scan(raw: Any, dirs: Sequence[str], files: Sequence[str]) -> Optional[Scan]:
    """The scan's answer, checked. None when it is not an answer at all. A picked path
    that is not in the tree is dropped."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("tradable"), bool):
        return None
    docs: list[str] = []
    picks = raw.get("documents")
    for p in picks if isinstance(picks, list) else []:
        f = picked(p, dirs, files)
        if f and f not in docs:
            docs.append(f)
        if len(docs) >= MAX_DOCS:
            break
    tradable = bool(raw["tradable"])
    return Scan(tradable=tradable, why=prompts._clip(str(raw.get("why") or ""), 240),
                documents=docs if tradable else [])


def stands_for(name: str) -> tuple[str, ...]:
    """The US-listed funds that stand for an asset named in plain words (a crypto asset,
    a sector) — the desk's own table. () when nothing does."""
    probe = f" {str(name or '').lower()} "
    for words, etfs in SECTOR_ETFS:
        if any(w in probe for w in words):
            return tuple(etfs)
    return ()


def _unit(v: Any, lo: float = 0.0) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    if x != x:                                         # NaN
        return 0.0
    return round(min(1.0, max(lo, x)), 2)


def _flat(s: Any) -> str:
    return " ".join(str(s or "").split()).lower()


def parse_verdict(raw: Any, text: str = "") -> Optional[RepoVerdict]:
    """The verdict, checked. None when it is not an answer at all (no stance, or no
    "what").

    A ticker that is not written like one (capitals, or a leading $) is dropped —
    except a plain asset word the desk's table knows ("bitcoin", "BTC"), which becomes
    the first fund that stands for it. Whether a symbol really trades is not checked
    here: that needs market data, which this watch never reads. Numbers are clamped; a sentiment whose sign contradicts the stance is turned to
    the stance's side; a neutral stance moves nothing, so it carries no tickers. The
    quoted evidence is looked for in ``text``."""
    if not isinstance(raw, Mapping):
        return None
    stance = str(raw.get("stance") or "").strip().lower()
    what = raw.get("what")
    if stance not in STANCES or not isinstance(what, str) or not what.strip():
        return None
    sentiment = _unit(raw.get("sentiment"), -1.0)
    if stance == "bullish":
        sentiment = abs(sentiment)
    elif stance == "bearish":
        sentiment = -abs(sentiment)
    else:
        sentiment = 0.0
    affected: list[Affected] = []
    rows = raw.get("affected")
    for a in rows if isinstance(rows, list) and stance != "neutral" else []:
        if not isinstance(a, Mapping):
            continue
        direction = str(a.get("direction") or "").strip().lower()
        given = " ".join(str(a.get("ticker") or "").split())
        name = given.lstrip("$")
        if direction not in ("up", "down") or not _ASSET_NAME.match(name):
            continue
        fund = stands_for(name)
        if fund:
            ticker = fund[0]
        elif given.startswith("$") or name.isupper():
            ticker = name.upper()              # written the way a ticker is written
        else:
            continue                           # a plain word nothing here stands for
        if not _TICKER.match(ticker) or any(x.ticker == ticker for x in affected):
            continue
        affected.append(Affected(ticker, direction, _unit(a.get("confidence")),
                                 prompts._clip(str(a.get("why") or ""), 120)))
        if len(affected) >= MAX_AFFECTED:
            break
    asset = " ".join(str(raw.get("asset") or "").split()).lower()
    evidence = prompts._clip(str(raw.get("evidence") or ""), 300)
    quote = _flat(str(raw.get("evidence") or "")).strip("\"'“”‘’ .…")
    horizon = str(raw.get("horizon") or "").strip().lower()
    return RepoVerdict(
        what=prompts._clip(what, 300), means=prompts._clip(str(raw.get("means") or ""), 500),
        stance=stance, sentiment=sentiment, materiality=_unit(raw.get("materiality")),
        confidence=_unit(raw.get("confidence")), is_new=raw.get("is_new") is not False,
        asset=asset if _ASSET_NAME.match(asset) else "", affected=affected,
        horizon=horizon if horizon in HORIZONS else "days", evidence=evidence,
        evidence_found=bool(quote) and len(quote) >= 12 and quote in _flat(text),
        flips_if=prompts._clip(str(raw.get("flips_if") or ""), 300))


# ------------------------------------------------------------------- GitHub --

class GitHub:
    """Read-only calls to GitHub's public API. A token is optional (public data needs
    none) but without one the allowance is 60 requests an hour. ``remaining`` is the
    allowance GitHub last reported, None before the first answer."""

    def __init__(self, get: Get, token: str = ""):
        self._get = get
        self._token = token
        self.remaining: Optional[int] = None
        self.calls = 0
        self.limits = 0            # answers that were GitHub's request limit (see _call)

    def __repr__(self) -> str:                          # never show the token
        return f"GitHub(token={'set' if self._token else 'none'}, calls={self.calls})"

    def _headers(self, raw: bool) -> dict[str, str]:
        h = {"Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
             "User-Agent": USER_AGENT, "X-GitHub-Api-Version": "2022-11-28"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    async def _call(self, path: str, *, raw: bool = False) -> tuple[int, Any]:
        status, body, headers = await self._get(API + path, self._headers(raw))
        self.calls += 1
        left = {str(k).lower(): v for k, v in (headers or {}).items()}.get("x-ratelimit-remaining")
        try:
            self.remaining = int(left) if left is not None else self.remaining
        except (TypeError, ValueError):
            pass
        # A 403 is the request limit only when the allowance is gone or GitHub says when
        # to come back (its second, burst limit). It also answers 403 for a repository
        # it has blocked and for a file too large to serve, with requests to spare:
        # that is a refusal of one thing, not a limit.
        heads = {str(k).lower() for k in (headers or {})}
        if status == 429 or (status == 403 and (
                (left is not None and self.remaining == 0) or "retry-after" in heads)):
            self.limits += 1
        return status, body

    async def org_repos(self, org: str, *, per_page: int = 30, page: int = 1,
                        sort: str = "created") -> tuple[int, list]:
        """One page of the organisation's public repositories, newest first (by when
        created, or with ``sort="pushed"`` by when last pushed to)."""
        status, body = await self._call(
            f"/orgs/{quote(org, safe='')}/repos?type=public&sort={sort}&direction=desc"
            f"&per_page={per_page}" + (f"&page={page}" if page > 1 else ""))
        return status, body if isinstance(body, list) else []

    async def org_recent(self, org: str) -> tuple[int, list]:
        """The 100 repositories last pushed to — one request. A repository that has
        just been published nearly always has a fresh push (its release commit), so
        this is the cheap check between full listings (``org_all_repos``)."""
        return await self.org_repos(org, per_page=100, sort="pushed")

    async def org_all_repos(self, org: str, *, max_pages: int = MAX_PAGES
                            ) -> tuple[int, list, bool]:
        """Every public repository of the organisation → (status, rows, complete). The
        whole list, not the newest few: a repository opened today may have been created
        in private years ago, and would sit far down a list sorted by creation date.
        ``complete`` False = it has more than ``max_pages`` × 100."""
        rows: list = []
        for page in range(1, max_pages + 1):
            status, got = await self.org_repos(org, per_page=100, page=page)
            if status != 200:
                return status, rows, False
            rows += got
            if len(got) < 100:
                return 200, rows, True
        return 200, rows, False

    async def tree(self, repo: Repo) -> tuple[int, Any]:
        return await self._call(
            f"/repos/{repo.org}/{repo.name}/git/trees/{quote(repo.branch, safe='')}?recursive=1")

    async def folder(self, repo: Repo, path: str = "") -> tuple[int, list[str], list[str]]:
        """One folder's own entries → (status, folders, files), as full paths."""
        status, body = await self._call(
            f"/repos/{repo.org}/{repo.name}/contents/{quote(path.strip('/'), safe='/')}")
        dirs, files = [], []
        for e in body if status == 200 and isinstance(body, list) else []:
            if isinstance(e, Mapping) and isinstance(e.get("path"), str):
                (dirs if e.get("type") == "dir" else files).append(e["path"])
        return status, dirs, files

    async def readme(self, repo: Repo) -> tuple[int, str]:
        status, body = await self._call(f"/repos/{repo.org}/{repo.name}/readme", raw=True)
        return status, body if status == 200 and isinstance(body, str) else ""

    async def document(self, repo: Repo, path: str) -> tuple[int, str]:
        status, body = await self._call(
            f"/repos/{repo.org}/{repo.name}/contents/{quote(path, safe='/')}", raw=True)
        return status, body if status == 200 and isinstance(body, str) else ""


# --------------------------------------------------------------- one repository --

#: (system, user, schema, stage) → (answer|None, model, note on what went wrong).
Ask = Callable[[str, str, dict, str], Awaitable[tuple[Optional[dict], str, str]]]


#: The pseudo-path of the repository's own readme (or description), judged when the
#: scan found something traded but picked no document that can be read.
README = "readme"


@dataclass
class DocVerdict:
    path: str                      # what the scan picked
    file: str = ""                 # the file that was read for it ("" = none)
    verdict: Optional[RepoVerdict] = None
    model: str = ""
    note: str = ""                 # why there is no verdict
    retry: bool = False            # … for a passing reason: another try is worth it


@dataclass
class Outcome:
    """What the watch made of one repository."""
    repo: Repo
    state: str                     # "read" | "not read" | "no answer"
    why: str = ""
    folders: int = 0
    files: int = 0
    walked: bool = False           # the full listing was cut short; two levels were walked
    scan: Optional[Scan] = None
    model: str = ""
    docs: list[DocVerdict] = field(default_factory=list)
    limited: bool = False          # GitHub's request limit was hit during this read
    readme: str = field(default="", repr=False)    # kept for a later try at README

    @property
    def unfinished(self) -> bool:
        """True when another try could add something: the scan got no answer, or a
        picked document has no verdict for a passing reason (a failed request, a model
        that did not answer)."""
        return self.state == "no answer" or any(
            d.verdict is None and d.retry for d in self.docs)

    @property
    def waiting_for(self) -> str:
        """Why it is unfinished, in the words of what failed."""
        if self.state == "no answer":
            return self.why
        return next((d.note for d in self.docs if d.verdict is None and d.retry), "")


async def listing(gh: GitHub, repo: Repo) -> tuple[list[str], list[str], bool, int]:
    """The repository's folders and files → (folders, files, walked, status). The full
    listing in one request when GitHub gives all of it; when it is cut short, the top
    level and the first ``MAX_TOP_FOLDERS`` folders under it instead — cut listings come
    back depth first, so they can hold one folder's thousands of files and none of its
    siblings. ``status`` is 200 when a listing was read, else GitHub's last answer."""
    status, tree = await gh.tree(repo)
    dirs, files, cut = tree_paths(tree if status == 200 else None)
    if status == 200 and not cut:
        return dirs, files, False, 200
    status, dirs, files = await gh.folder(repo)
    if status != 200:
        return [], [], True, status
    for top in [d for d in sorted(dirs) if not d.startswith(".")][:MAX_TOP_FOLDERS]:
        _, d2, f2 = await gh.folder(repo, top)
        dirs, files = dirs + d2, files + f2
    return dirs, files, True, 200


_ABSENT = (200, 404, 409)          # an answer about the content: it is there, or it is not


def limits(gh: Any) -> int:
    """How many of the client's answers so far were GitHub's request limit."""
    return int(getattr(gh, "limits", 0) or 0)


async def look(gh: GitHub, ask: Ask, repo: Repo, prior: Optional[Outcome] = None) -> Outcome:
    """Read one newly published repository the way the watch does: scan its names, then
    a verdict on each document the scan picked. Never raises on a bad answer — it is
    recorded.

    ``Outcome.unfinished`` says another try is worth it: the scan got no usable answer,
    GitHub could not be read, or a picked document has no verdict for a passing reason.
    Pass that outcome back as ``prior`` and only what is missing is done again — the
    scan and the verdicts already made are kept, and not paid for twice."""
    if repo.skip:
        return Outcome(repo, "not read", repo.skip)
    before = limits(gh)
    if prior is not None and prior.state == "read" and prior.scan is not None:
        out = prior
        out.limited = False
    else:
        out = await _scan(gh, ask, repo)
        if out.state != "read":
            out.limited = limits(gh) > before
            return out
    for doc in out.docs:
        if doc.verdict is not None or (doc.note and not doc.retry):
            continue
        doc.note, doc.retry = "", False
        if doc.path == README and not doc.file:
            text = out.readme
        else:
            status, text = await gh.document(repo, doc.file)
            if status != 200 or not text.strip():
                doc.note = f"could not be fetched (HTTP {status})"
                doc.retry = status not in _ABSENT     # an empty or missing file stays so
                continue
        raw, doc.model, note = await ask(
            *verdict_prompt(repo, doc.file or "README", text), VERDICT_SCHEMA, "repo_verdict")
        doc.verdict = parse_verdict(raw, text[:DOC_CHARS])
        if doc.verdict is None:
            doc.note, doc.retry = note or "unreadable answer", True
    # the request limit, as against a refusal of one repository or file (GitHub._call)
    out.limited = limits(gh) > before
    return out


async def _scan(gh: GitHub, ask: Ask, repo: Repo) -> Outcome:
    """The listing, the readme and the scan → an outcome whose ``docs`` name each file
    to judge (none judged yet)."""
    dirs, files, walked, ls = await listing(gh, repo)
    rs, readme = await gh.readme(repo)
    # 404 / 409 = there is no such thing (no readme, an empty repository): an answer.
    # Anything else that is not 200 (a limit, a timeout) says nothing about the content.
    bad = next((x for x in (ls, rs) if x not in _ABSENT), None)
    if bad is not None and not readme and not files:
        return Outcome(repo, "no answer", f"GitHub could not be read (HTTP {bad})")
    if not readme and not any(f.lower().endswith(DOC_SUFFIXES) for f in files):
        return Outcome(repo, "not read", "no readme and no document", len(dirs), len(files),
                       walked)
    raw, model, note = await ask(*scan_prompt(repo, readme, shown_names(dirs, files)),
                                 SCAN_SCHEMA, "repo_scan")
    scan = parse_scan(raw, dirs, files)
    out = Outcome(repo, "read", "", len(dirs), len(files), walked, scan, model, readme=readme)
    if scan is None:
        out.state, out.why = "no answer", note or "unreadable answer"
        return out
    taken: set[str] = set()
    for path in scan.documents:
        file = resolve_document(path, dirs, files)
        if file is None and path in dirs:            # a walked listing stops above it
            status, _, inside = await gh.folder(repo, path)
            if status not in _ABSENT:                # not known: the scan is done again
                out.state, out.why = "no answer", f"GitHub could not be read (HTTP {status})"
                return out
            file = resolve_document(path, dirs, list(files) + inside)
        if file is None:
            out.docs.append(DocVerdict(path, note="nothing to read in it"))
        elif file not in taken:                      # a folder and its own readme: once
            taken.add(file)
            out.docs.append(DocVerdict(path, file))
    # Something traded, and no document to judge it by (the scan may answer so when the
    # readme or the description itself makes the claim, or copy a name wrongly): the
    # verdict is made on the readme, else the description.
    if scan.tradable and not taken:
        out.readme = readme or repo.description
        if out.readme.strip():
            out.docs.append(DocVerdict(README))
    return out
