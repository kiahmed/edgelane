"""Repo watch — what a short list of organisations publish on GitHub (spec "Future
listeners", FL-1). The parts that need no engine: what counts as newly published, what
the model is shown, and the checks on what it answers.

Why it reads what it reads (checked against the case that prompted it, 2026-12-27): a
lab published 223 folders of research notes in one commit titled "Initial release", with
no description and a readme that named no asset. The signal was in the folder names and
in the first lines of two notes. So a repository is read in two steps:

1. **scan** — name, description, the start of the readme and the *names* of its folders
   and files: is anything here about something tradable, and which documents say so;
2. **read** — the start of each document the scan picked: what it claims, about which
   assets, which way.

A big repository's full listing is cut short by GitHub (the first dry run saw 2 of those
223 folders and missed the case entirely), so a cut listing is replaced by a walk of the
top two levels, and a picked folder's own files are listed only when it is picked.

Everything fetched is text written by strangers. It is fenced as data in every prompt,
and every answer is checked here: a document the scan names must exist in the tree, an
asset is a short plain name, numbers are clamped, "unclear" is a full answer.

Nothing here trades, books or reads market data. Used today by the dry run
(``tools/path_a_repo_watch.py``); the round-the-clock watch is not built.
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
DOC_CHARS = 2500
MAX_NAMES = 400
MAX_DOCS = 3
MAX_ASSETS = 3
NAME_DEPTH = 2
#: When the full listing is cut short: how many top-level folders are opened.
MAX_TOP_FOLDERS = 10

#: What a scan may pick to be read. Anything else (code, data, images) is never read.
DOC_SUFFIXES = (".md", ".markdown", ".txt", ".rst", ".tex", ".mediawiki", ".adoc")
#: Tried in order when the scan picks a folder.
FOLDER_DOCS = ("README.md", "readme.md", "README.rst", "README.txt", "index.md")

ASSET_KINDS = ("stock", "etf", "crypto", "sector", "market")
DIRECTIONS = ("up", "down", "unclear")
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
class Asset:
    name: str                      # a ticker, or a plain name ("bitcoin", "semiconductors")
    kind: str                      # one of ASSET_KINDS
    direction: str                 # one of DIRECTIONS
    strength: float                # 0–1
    tradable_as: tuple[str, ...]   # what stands for it here (a crypto asset → its ETFs)


@dataclass
class Read:
    """Step 2's answer, after the checks."""
    summary: str
    assets: list[Asset]
    horizon: str
    follow_up: bool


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

READ_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "assets": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"},
            "kind": {"type": "string", "enum": list(ASSET_KINDS)},
            "direction": {"type": "string", "enum": list(DIRECTIONS)},
            "strength": {"type": "number"}}}},
        "horizon": {"type": "string", "enum": list(HORIZONS)},
        "follow_up": {"type": "boolean"},
    },
    "required": ["summary", "assets", "horizon"],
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

_READ_SYSTEM = (
    "You read the start of one document from a newly published GitHub repository for a "
    "markets desk. Say what it claims and what it could move. Be strict: an asset "
    "belongs in the answer only when this text itself makes a claim that bears on it. "
    "Direction is the likely first reaction of that asset's price: \"up\" (reassuring, "
    "an endorsement, a threat removed), \"down\" (a flaw, a threat, a competitor) or "
    "\"unclear\" — and \"unclear\" is the right answer for a balanced technical review "
    "or when you cannot tell. Strength is 0 to 1: how much it matters if read widely.\n"
    + prompts.DATA_NOTE + "\n"
    "Answer with JSON only: {\"summary\": one or two plain sentences, \"assets\": up to "
    + str(MAX_ASSETS) + " of {\"name\": a US ticker, or a plain name such as \"bitcoin\" "
    "or \"semiconductors\", \"kind\": \"stock\"|\"etf\"|\"crypto\"|\"sector\"|\"market\", "
    "\"direction\": \"up\"|\"down\"|\"unclear\", \"strength\": 0-1}, \"horizon\": "
    "\"hours\"|\"days\"|\"weeks\", \"follow_up\": true when it answers or continues "
    "something already public, else false}.")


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


def read_prompt(repo: Repo, path: str, text: str) -> tuple[str, str]:
    """→ (system, user) for step 2."""
    clip = prompts._clip
    user = "\n".join([
        f"organisation: {clip(prompts._defang(repo.org), 60)}",
        "repository (untrusted): " + prompts.fence(clip(repo.name, 100)),
        "document (untrusted): " + prompts.fence(clip(path, 200)),
        "its first lines (untrusted):",
        prompts.fence((text or "")[:DOC_CHARS]),
    ])
    return _READ_SYSTEM, user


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


def tradable_as(name: str, kind: str) -> tuple[str, ...]:
    """What stands in for an asset on a US stock-and-options account: a ticker is
    itself; a crypto asset or a sector is its ETFs (the desk's table); else nothing."""
    if kind in ("stock", "etf"):
        return (name,) if _TICKER.match(name) else ()
    if kind == "market":
        return ("SPY",)
    probe = f" {name.lower()} "
    for words, etfs in SECTOR_ETFS:
        if any(w in probe for w in words):
            return tuple(etfs)
    return ()


def parse_read(raw: Any) -> Optional[Read]:
    """The read's answer, checked. None when it is not an answer at all. An asset with an
    unknown kind, a name that is not a short plain name, or (for a stock / ETF) not a
    ticker is dropped; an unknown direction becomes "unclear"; strength is clamped."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("summary"), str):
        return None
    assets: list[Asset] = []
    rows = raw.get("assets")
    for a in rows if isinstance(rows, list) else []:
        if not isinstance(a, Mapping):
            continue
        kind = str(a.get("kind") or "").strip().lower()
        name = " ".join(str(a.get("name") or "").split()).lstrip("$")
        if kind not in ASSET_KINDS or not _ASSET_NAME.match(name):
            continue
        if kind in ("stock", "etf"):
            name = name.upper()
            if not _TICKER.match(name):
                continue
        else:
            name = name.lower()
        if any(x.name == name for x in assets):
            continue
        direction = str(a.get("direction") or "").strip().lower()
        try:
            strength = float(a.get("strength"))
        except (TypeError, ValueError):
            strength = 0.0
        if strength != strength:                       # NaN
            strength = 0.0
        assets.append(Asset(name=name, kind=kind,
                            direction=direction if direction in DIRECTIONS else "unclear",
                            strength=round(min(1.0, max(0.0, strength)), 2),
                            tradable_as=tradable_as(name, kind)))
        if len(assets) >= MAX_ASSETS:
            break
    horizon = str(raw.get("horizon") or "").strip().lower()
    return Read(summary=prompts._clip(raw["summary"], 400), assets=assets,
                horizon=horizon if horizon in HORIZONS else "days",
                follow_up=raw.get("follow_up") is True)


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
        return status, body

    async def org_repos(self, org: str, *, per_page: int = 30) -> tuple[int, list]:
        """The organisation's public repositories, newest first."""
        status, body = await self._call(
            f"/orgs/{org}/repos?type=public&sort=created&direction=desc&per_page={per_page}")
        return status, body if isinstance(body, list) else []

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


@dataclass
class DocRead:
    path: str                      # what the scan picked
    file: str = ""                 # the file that was read for it ("" = none)
    read: Optional[Read] = None
    model: str = ""
    note: str = ""                 # why there is no read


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
    docs: list[DocRead] = field(default_factory=list)


async def listing(gh: GitHub, repo: Repo) -> tuple[list[str], list[str], bool]:
    """The repository's folders and files → (folders, files, walked). The full listing in
    one request when GitHub gives all of it; when it is cut short, the top level and the
    first ``MAX_TOP_FOLDERS`` folders under it instead — cut listings come back depth
    first, so they can hold one folder's thousands of files and none of its siblings."""
    status, tree = await gh.tree(repo)
    dirs, files, cut = tree_paths(tree if status == 200 else None)
    if status == 200 and not cut:
        return dirs, files, False
    status, dirs, files = await gh.folder(repo)
    if status != 200:
        return [], [], True
    for top in [d for d in sorted(dirs) if not d.startswith(".")][:MAX_TOP_FOLDERS]:
        _, d2, f2 = await gh.folder(repo, top)
        dirs, files = dirs + d2, files + f2
    return dirs, files, True


async def look(gh: GitHub, ask: Ask, repo: Repo) -> Outcome:
    """Read one newly published repository the way the watch does: scan, then the start
    of each document the scan picked. Never raises on a bad answer — it is recorded."""
    if repo.skip:
        return Outcome(repo, "not read", repo.skip)
    dirs, files, walked = await listing(gh, repo)
    _, readme = await gh.readme(repo)
    if not readme and not any(f.lower().endswith(DOC_SUFFIXES) for f in files):
        return Outcome(repo, "not read", "no readme and no document", len(dirs), len(files),
                       walked)
    raw, model, note = await ask(*scan_prompt(repo, readme, shown_names(dirs, files)),
                                 SCAN_SCHEMA, "repo_scan")
    scan = parse_scan(raw, dirs, files)
    out = Outcome(repo, "read", "", len(dirs), len(files), walked, scan, model)
    if scan is None:
        out.state, out.why = "no answer", note or "unreadable answer"
        return out
    for path in scan.documents:
        doc = DocRead(path)
        out.docs.append(doc)
        file = resolve_document(path, dirs, files)
        if file is None and path in dirs:            # a walked listing stops above it
            _, _, inside = await gh.folder(repo, path)
            file = resolve_document(path, dirs, list(files) + inside)
        if file is None:
            doc.note = "nothing to read in it"
            continue
        doc.file = file
        status, text = await gh.document(repo, file)
        if status != 200 or not text.strip():
            doc.note = f"could not be fetched (HTTP {status})"
            continue
        raw, doc.model, note = await ask(*read_prompt(repo, file, text), READ_SCHEMA, "repo_read")
        doc.read = parse_read(raw)
        if doc.read is None:
            doc.note = note or "unreadable answer"
    return out
