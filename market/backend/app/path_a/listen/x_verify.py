"""X handle check before an auto row becomes a stream rule (review MED 4a, spec §18.2).

The source map is an LLM, and the desk seeds are typed by hand, so an auto X
row may name an impersonator, a dead account, or a parody. Every post a rule
matches is billed, so nothing unchecked goes into the stream.

One batched user lookup (``GET /2/users/by``, ≤ 100 names, app bearer) per
check run. A handle passes when:

- it exists and is not protected, and
- ``verified_type`` is ``business`` or ``government`` — or it has at least
  ``MIN_FOLLOWERS`` followers (a paid blue check alone proves nothing) — or, for a
  small company's own account, its profile links the company's site, it is at least
  ``SITE_MIN_AGE_DAYS`` old, has ``SITE_MIN_FOLLOWERS`` followers **and carries the
  company in its handle, name or bio** (the site's own name — ``monolithicpower`` for
  monolithicpower.com — a company alias, or the cashtag: a link alone is not enough
  for an account this small), and
  — or, for one of the company's people (chief executive, founder, officer:
  ``is_person_label``), no followers at all (owner, 2026-12-28: a growing company's
  chief executive can be all but unknown) when the profile itself says so — it links
  the company's site, or its bio gives a top role at the company (``says_role``) — and
  the account is at least ``PERSON_MIN_AGE_DAYS`` old —
  or X's organisation badge from the company's own account (below), and
- its name and bio don't call it a parody / fan / unofficial / satire account,
  or "not affiliated" (every row, the desk's globals too), and
- its bio doesn't say the account is no longer active (every row), and
- for rows that claim to BE the company or one of its people, the account is tied
  to the company in one of three ways: its name or bio names the company (one of
  its aliases, case-insensitive), or carries the ticker's cashtag, or **the website
  on its profile is the company's own site** — the same site as one of the ticker's
  saved investor-relations / web pages (``sites``). Every label counts as such a
  claim — company / CEO / executive / IR, a missing or unknown label — except
  reporter / analyst / journalist (they are not the company). With nothing to
  match, the claim can't be confirmed: it fails — but only once the company's name
  has been read (``can_fail``). Until then the row waits: nothing is recorded.

Why the website counts (owner, 2026-12-25). The company name comes from market data
and is the legal name; accounts use the brand. "SpaceX" does not contain "Space
Exploration Technologies", "John Deere USA" does not contain "Deere & Co", and a
one-word name ("Lumentum", "Intel") is too loose to match as text — so the
companies' own accounts were being switched off. The website is the tie the legal
name cannot give. It is evidence of *which* company an account belongs to, exactly
like the name; it is not proof against an impersonator, who can copy either — that
is still the job of the follower floor and X's organisation check, which are
unchanged.

**Products and people (owner, 2026-12-28).** A company's flagship product and its
chief executive have accounts of their own, and neither has to spell the company's
legal name or link its site: @claudeai, the CEO and a co-founder of Anthropic were all
switched off as "doesn't name Anthropic, PBC". Two more ties, each from what X
itself reports about the account, each to the company's OWN account — the ticker's
accepted row labelled company / official / IR, itself tied by the company's site or
X's organisation check, or typed by the owner (``anchors``):

- **X's organisation badge** (``affiliation``): the company's account has marked this
  one as its own. The account cannot give itself that badge — so it also stands in
  for the follower floor (a chief executive with 4,000 followers is still the chief
  executive). The mention below does not: anybody can write one.
- **the bio names the company's account** (``@anthropicai``) — the same thing as
  naming the company, and exact where a one-word name ("Anthropic", "Intel") is too
  loose to match as text. Not when the bio says it is over: a mention after "past",
  "former", "ex" and the like in the same line or sentence does not count
  ("Investor. Past: @intel, @amd" is not Intel).

A role beside the company's short name ("Anthropic CEO") is deliberately NOT a tie
(review, 2026-12-28): "Former CEO of Intel", "CEO at Intel 471", "CEO of Target
Hospitality" and "Growth Strategy President" all read the same.

The floors above (followers or X's organisation check, parody, inactive, protected)
are unchanged and come first: these only answer *which company*, as the name does.

A row that fails is kept but disabled, with the reason in its note. A row that
passes gets a ``[x:ok <date> …]`` mark in its note. Results are cached per
handle for ``CACHE_DAYS`` (memory, and the note mark across restarts). Manual
rows are never checked: the owner typed them. Each looked-up name counts toward
the X daily cap (the listener's ``lookup_users`` charges it).

**A rejection is not for ever** (owner, 2026-12-25). A row the check switched off is
judged again — and switched back on if it passes — when its mark is older than
``CACHE_DAYS``, or was made before ``RULES_DAY`` (the day these rules last changed:
bump it with any rule change, and every old verdict, pass or fail, is judged again
under the new rules). **The owner's switch always stands**: a row with a "no" mark
that the owner switches by hand is marked "by hand" (``hand_mark``) and is never
judged again, on or off. And a verdict is written only if the row is still as it
was judged (same switch, same note — ``was``): a row the owner switched while its
lookup was running is left exactly as the owner left it.

**A failed lookup is not repeated for ``LOOKUP_RETRY_S``.** The listener books a
lookup toward the day's X cap before the call, and the service starts the check on
every tick while rows wait — without the pause, a lookup that keeps failing would
use up the day's cap in about a minute and stop the stream (reviewer, 2026-12-25).
Rows already looked up are still judged from the cache meanwhile.

A site two tickers share ties an account to neither (``company_sites``) — also when
they are two share classes of one company (GOOGL / GOOG). Those accounts fall back
to the name rule: the safe direction.
"""
from __future__ import annotations

import logging
import re
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Sequence

from app.path_a.listen.models import DESK, SourceRow

log = logging.getLogger("edgelane.path_a.listen.x_verify")

MIN_FOLLOWERS = 5000
#: A small company's own account (its profile links the company's site): the floor
#: that stands in for MIN_FOLLOWERS. Impersonators are new accounts; this one is not.
SITE_MIN_FOLLOWERS = 500
SITE_MIN_AGE_DAYS = 730
#: One of the company's people (``is_person_label``) needs no followers at all — a
#: growing company's chief executive can be all but unknown (owner, 2026-12-28). What
#: stands in for the crowd is time: the account must be this old. A fresh account that
#: says it is somebody's chief executive is how a fake starts.
PERSON_MIN_AGE_DAYS = 730
CACHE_DAYS = 7
#: After a lookup that gave nothing: no new lookup for this long (each one is
#: booked toward the day's X cap before the call).
LOOKUP_RETRY_S = 15 * 60
#: The day the rules below last changed. A verdict marked before it is judged again.
RULES_DAY = date(2026, 12, 28)
BATCH = 100
TRUSTED_TYPES = frozenset({"business", "government"})
#: Labels that claim the account IS the company or one of its people.
IDENTITY_RE = re.compile(
    r"\b(company|official|corporate|ceo|cfo|coo|cto|chief|exec\w*|president|chair\w*|"
    r"founder|ir|investor[s]?)\b", re.I)
#: Labels of the company's OWN account: an accepted row with one is the anchor the
#: product and people accounts are tied to (``company_ties``).
_OWN_WORDS = frozenset({"company", "official", "corporate", "ir"})
_OWN_FILL = frozenset({"the", "main", "account", "x", "twitter", "news", "investor",
                       "investors", "relations", "and", "&", "/"})
#: A bio's way of saying it is over: an account named after one of these, in the same
#: line or sentence, is where the person WAS.
PAST_RE = re.compile(r"(?<![A-Za-z])(?:past|former|formerly|ex|previously|previous|prev|"
                     r"alum|alumni|alumnus|alumna|retired|was|until)(?![A-Za-z])", re.I)
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@])@([A-Za-z0-9_]{1,15})(?![A-Za-z0-9_])")
_STRONG_MARK_RE = re.compile(r"\[x:ok \d{4}-\d{2}-\d{2} (?:(?:business|government),|[^\]]*, links )")


def is_company_label(label: Optional[str]) -> bool:
    """Is this the label of the company's OWN account — "company", "official", "IR",
    "investor relations", "company official account" — and nothing else? "Company
    president", "activist investor" and "early investor" are people."""
    words = re.findall(r"[a-z&/]+", str(label or "").lower())
    if not words or not set(words) <= (_OWN_WORDS | _OWN_FILL):
        return False
    return bool(set(words) & _OWN_WORDS) or {"investor", "relations"} <= set(words)
#: Labels of one of the company's PEOPLE: its chief executive, a founder, an officer.
PERSON_RE = re.compile(
    r"(?<![a-z])(ceo|cfo|coo|cto|cio|cmo|cpo|cro|chief|president|chair\w*|"
    r"(?:co-?\s?)?founders?|officer|vp|svp|evp)(?![a-z])", re.I)
#: … and words that make such a label somebody else: who the person WAS, another
#: company's person, an outsider, an account about them.
NOT_PERSON_RE = re.compile(
    r"(?<![a-z])(former|formerly|ex|past|retired|rival|competitor|customer|supplier|"
    r"investor|activist|seller|fan|product|news|team)(?![a-z])", re.I)
#: The roles a bio has to give, beside the company, for a small account to be taken
#: as one of the company's people (``says_role``).
TOP_ROLE_RE = re.compile(
    r"(?<![A-Za-z])(ceo|cfo|coo|cto|cio|chief|president|chair(?:man|woman|person)?|"
    r"(?:co-?\s?)?founder)(?![A-Za-z])", re.I)
_PART_RE = re.compile(r"[\n\r.;|•·]+")
#: Labels that are NOT the company (no name/bio match needed).
NOT_IDENTITY_RE = re.compile(r"\b(reporter|analyst|journalist|correspondent|editor|writer)s?\b",
                             re.I)
#: Self-declared non-official accounts.
PARODY_RE = re.compile(r"\b(parody|fan|fans|fanpage|fan account|unofficial|satire|satirical)\b"
                       r"|not\s+affiliated", re.I)
#: The account's own bio says it is no longer used.
INACTIVE_RE = re.compile(
    r"no longer (?:be(?:ing)? )?(?:active|in use|used|monitored|updated|maintained)"
    r"|account (?:is|has been) (?:now )?(?:inactive|retired|archived|closed)"
    r"|inactive account|(?:has|have|we(?:'ve|’ve)?) moved to @", re.I)
#: Hosts many companies share: a profile linking one of these is tied to no company.
SHARED_HOSTS = frozenset({
    "x.com", "twitter.com", "t.co", "linkedin.com", "facebook.com", "instagram.com",
    "youtube.com", "youtu.be", "tiktok.com", "threads.net", "linktr.ee", "bit.ly",
    "businesswire.com", "prnewswire.com", "globenewswire.com", "sec.gov", "yahoo.com",
    "google.com", "q4inc.com", "q4cdn.com", "gcs-web.com", "medium.com", "substack.com",
    "github.io", "github.com", "wordpress.com", "notion.site", "wikipedia.org",
    # news and quote sites: a page about a company there is not the company's site
    "stocktitan.net", "seekingalpha.com", "marketwatch.com", "investing.com",
    "benzinga.com", "thefly.com", "nasdaq.com", "nyse.com", "bloomberg.com",
    "reuters.com", "cnbc.com", "wsj.com", "barrons.com", "fool.com", "marketbeat.com",
    "tipranks.com", "finviz.com", "tradingview.com", "accesswire.com", "newsfilecorp.com"})
_TWO_LEVEL = frozenset({"co.uk", "com.au", "co.jp", "com.cn", "co.kr", "com.br", "co.in",
                        "com.sg", "co.il", "com.tw", "com.hk", "co.nz", "com.mx"})
MARK_RE = re.compile(r"\[x:(ok|no) (\d{4}-\d{2}-\d{2})[^\]]*\]")
#: A rejected row the owner switched on by hand (``hand_mark``): the owner's from then on.
HAND = "by hand"
HAND_RE = re.compile(r"\[x:no \d{4}-\d{2}-\d{2} " + HAND + r"\b")
#: ``judge_user``'s answer when the company's name is needed and has not been read.
WAIT = "company name not read yet"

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


def by_hand(note: Optional[str]) -> bool:
    """True for a rejected row the owner switched on by hand (``hand_mark``)."""
    return HAND_RE.search(note or "") is not None


def hand_mark(note: Optional[str], day: date) -> Optional[str]:
    """The note of a row with a "no" mark that the owner is switching by hand (on, or
    off again): its mark says so from now on (and keeps why it was rejected). None
    when the row has no "no" mark, or is already marked."""
    m = MARK_RE.search(note or "")
    if not m or m.group(1) != "no" or by_hand(note):
        return None
    was = m.group(0)[len(f"[x:no {m.group(2)}"):-1].strip()
    return with_mark(note, "no", day, f"{HAND}; the check said: {was}" if was else HAND)


def _age_days(user: Mapping[str, Any], now: datetime) -> float:
    """How old the account is (0 when X didn't say)."""
    try:
        made = datetime.fromisoformat(str(user.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if made.tzinfo is None:
        made = made.replace(tzinfo=timezone.utc)
    return max(0.0, (now - made).total_seconds() / 86400.0)


def site_of(url: Any) -> str:
    """The site a link belongs to: 'https://ir.spacex.com/news/' → 'spacex.com'
    ('' for junk or a host many companies share)."""
    s = str(url or "").strip().lower()
    if not s:
        return ""
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", s).split("/")[0].split("?")[0].split("#")[0]
    host = host.split("@")[-1].split(":")[0].strip(".")
    labels = [x for x in host.split(".") if x]
    if len(labels) < 2 or not all(re.fullmatch(r"[a-z0-9-]+", x) for x in labels):
        return ""
    n = 3 if ".".join(labels[-2:]) in _TWO_LEVEL and len(labels) >= 3 else 2
    site = ".".join(labels[-n:])
    return "" if site in SHARED_HOSTS else site


def is_company_page(row: Any) -> bool:
    """Is this saved row one of the company's OWN pages? An investor-relations page
    is; a web page is when the source map listed it. A web page added by hand can be
    anybody's (a trade paper, a blog): it is not taken for the company's site, and it
    is something the person wants read (``coverage``: a fault, since nothing reads it)."""
    p = getattr(row, "platform", None)
    return p == "ir" or (p == "web" and getattr(row, "origin", "auto") != "manual")


def company_sites(rows: Iterable[Any]) -> dict[str, set[str]]:
    """ticker → the sites of its own pages (``is_company_page``) that belong to that
    ticker alone. A site two tickers share (an outside host) ties an account to
    neither and is left out."""
    by_site: dict[str, set[str]] = {}
    for r in rows or ():
        if not is_company_page(r) or getattr(r, "ticker", None) in (None, DESK):
            continue
        site = site_of(getattr(r, "handle", ""))
        if site:
            by_site.setdefault(site, set()).add(str(r.ticker).upper())
    out: dict[str, set[str]] = {}
    for site, tickers in by_site.items():
        if len(tickers) == 1:
            out.setdefault(next(iter(tickers)), set()).add(site)
    return out


def _profile_sites(user: Mapping[str, Any]) -> set[str]:
    urls = [user.get("url")]
    ent = ((user.get("entities") or {}).get("url") or {}).get("urls") or []
    for u in ent if isinstance(ent, list) else []:
        if isinstance(u, dict):
            urls += [u.get("expanded_url"), u.get("unwound_url"), u.get("display_url")]
    return {s for s in (site_of(u) for u in urls) if s}


def _site_match(user: Mapping[str, Any], sites: Iterable[str]) -> str:
    """The company's site the profile links to ('' if none)."""
    want = {str(s or "").lower() for s in sites or () if s}
    hit = sorted(_profile_sites(user) & want)
    return hit[0] if hit else ""


def _squash(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _carries_company(user: Mapping[str, Any], site: str, aliases: Iterable[str],
                     ticker: Optional[str]) -> bool:
    """The account carries the company itself, not just a link to it: the site's own
    name in its handle or display name ("monolithicpower" for monolithicpower.com),
    one of the company's aliases in its name or bio, or the ticker's cashtag."""
    brand = _squash(str(site or "").split(".")[0])
    if len(brand) >= 4 and (brand in _squash(user.get("username"))
                            or brand in _squash(user.get("name"))):
        return True
    names = _strong_aliases(aliases)
    return bool(names and _names_match(user, names)) or _cashtag(user, ticker)


def _handle_of(url: Any) -> str:
    """'https://twitter.com/AnthropicAI' → 'anthropicai' ('' for anything else)."""
    m = re.match(r"^(?:https?://)?(?:www\.)?(?:twitter|x)\.com/@?([A-Za-z0-9_]{1,15})/?$",
                 str(url or "").strip())
    return m.group(1).lower() if m else ""


def _bio_mentions(user: Mapping[str, Any]) -> set[str]:
    """The accounts the bio names with an @ as where the account IS now: one that
    follows "past", "former", "ex" … in the same line or sentence is left out."""
    out: set[str] = set()
    for part in _PART_RE.split(str(user.get("description") or "")):
        for m in _MENTION_RE.finditer(part):
            if PAST_RE.search(part[:m.start()]) or \
                    re.match(r"\s*(?:alum|alumni|alumnus|alumna)(?![A-Za-z])", part[m.end():], re.I):
                continue
            out.add(m.group(1).lower())
    return out


def company_tie(user: Mapping[str, Any], anchors: Iterable[str]) -> str:
    """How this account is tied to the company through the company's own account(s)
    ``anchors``, in the words the note keeps; '' when it is not. An account is never
    its own anchor."""
    h = badge_of(user, anchors)
    if h:
        return f"X marks it as @{h}'s"
    hit = sorted(_bio_mentions(user) & _others(user, anchors))
    return f"bio names @{hit[0]}" if hit else ""


def _others(user: Mapping[str, Any], anchors: Iterable[str]) -> set[str]:
    me = str(user.get("username") or "").lower()
    return {str(a or "").strip().lstrip("@").lower() for a in anchors or ()} - {"", me}


def badge_of(user: Mapping[str, Any], anchors: Iterable[str]) -> str:
    """The company's own account whose organisation badge X shows on this one ('' if
    none). The badge is given by that account, through X — never by this one."""
    aff = user.get("affiliation") if isinstance(user.get("affiliation"), dict) else {}
    h = _handle_of(aff.get("url"))
    return h if h and h in _others(user, anchors) else ""


def _own_proof(user: Optional[Mapping[str, Any]], sites: Iterable[str]) -> bool:
    """Is this account the company's by more than words: X's organisation check, or
    the company's own site on its profile? Only such an account is an anchor — one
    that passed by a name or a mention must not let others in."""
    if not user:
        return False
    return str(user.get("verified_type") or "").lower() in TRUSTED_TYPES or \
        bool(_site_match(user, sites))


def company_anchors(rows: Iterable[Any]) -> dict[str, set[str]]:
    """ticker → its own accepted X accounts: a row labelled as the company's own
    (``is_company_label``), switched on, not removed, that the owner typed or that the
    check passed on X's organisation check or the company's site (its mark says so).
    One the check accepted by its main name alone (``main_name_tie``) is not an anchor:
    a first word can be another company's, and an anchor lets other accounts in."""
    out: dict[str, set[str]] = {}
    for r in rows or ():
        if getattr(r, "platform", None) != "x" or getattr(r, "ticker", None) in (None, DESK):
            continue
        if not getattr(r, "enabled", False) or getattr(r, "removed", False):
            continue
        if not is_company_label(getattr(r, "label", None)):
            continue
        note = getattr(r, "note", None) or ""
        if getattr(r, "origin", "auto") == "manual" or \
                (_STRONG_MARK_RE.search(note) and not _MAIN_MARK_RE.search(note)):
            out.setdefault(str(r.ticker).upper(), set()).add(
                str(r.handle).strip().lstrip("@").lower())
    return out


def is_person_label(label: Optional[str]) -> bool:
    """Is this row one of the company's own people — "CEO", "Co-founder & Head of
    Public Benefit", "CTO"? Not a reporter or an analyst, not the company's own account
    and not a product's."""
    s = str(label or "")
    return bool(PERSON_RE.search(s)) and not NOT_PERSON_RE.search(s) and \
        not NOT_IDENTITY_RE.search(s) and not is_company_label(s)


def says_role(user: Mapping[str, Any], aliases: Iterable[str], ticker: Optional[str],
              anchors: Iterable[str]) -> bool:
    """Does the bio itself give a top role AT the company — the role and the company
    (its name, its cashtag or its own account) in the same line or sentence, with no
    word there that says it is over? "CTO @datadoghq" does. "Long $MU since 2016",
    "Process engineer at Micron Technology", "Former CFO of Micron Technology" and
    "Ask @microntech why my RAM died" do not. This is not a tie (a role beside a
    one-word name is everywhere): it is a second condition on an account that already
    has one."""
    names = _strong_aliases(aliases)
    own = _others(user, anchors)
    for part in _PART_RE.split(str(user.get("description") or "")):
        if not TOP_ROLE_RE.search(part) or PAST_RE.search(part):
            continue
        here = {"description": part}
        if (names and _names_match(here, names)) or _cashtag(here, ticker) or \
                {m.group(1).lower() for m in _MENTION_RE.finditer(part)} & own:
            return True
    return False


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


#: First words that say nothing about WHICH company: everyday words, places, and the
#: words half the market starts with. A company whose name begins with one of these
#: ("Strategy Inc", "Space Exploration Technologies", "Target", "Visa", "General
#: Motors", "Palo Alto Networks") is not matched by that word alone — the full name,
#: the cashtag, the company's site or its own account still tie it, as before.
EVERYDAY = frozenset("""
    advance advanced affirm air alliance allied alpha america american analog apple applied
    arch arm arrow associated atlantic atlas aurora auto bank bath beyond best big bio black
    block blue boston box bright british broad brown builders camping canadian capital cardinal
    carnival carrier celsius central century charter chart check choice church cinemark citizens
    city civic clean clear coastal coherent college columbia comfort commerce community compass
    concrete consolidated constellation continental core corning corporate costar country credit
    crown data delta digital direct discover discovery dollar domino dominion dover dream duke
    dynamic eagle east eastern edge element elastic electronic emerald emerging energy enterprise
    entergy equity essential eastman ever evolution exact express extra extreme federal fidelity
    fifth first five flex focus ford fortune forward four franklin freedom frontier fresh
    gap general genuine global globe gold golden grand granite great green group guardian
    harbor health healthcare heritage hill home honest host hub huntington ideal illinois
    independent industrial insight inspire integrated intelligent inter international intuitive
    iron jack james key keystone kinder king lake land las liberty life light lincoln live
    madison main marathon marine market match meridian meta metro mid middle midland mister
    modern monster morning mountain mister mobile national nations native natural navigator
    new news next noble north northern northwest nova ocean old one open option oracle orange
    organic pacific palo paramount park partners path patriot peak penn people performance
    phillips pilgrim pinnacle pioneer planet plains planet point polar pool popular post power
    premier presidio pride prime principal progressive prosperity public pure quality quest
    range rapid real red regional regions reliance republic resources rent rocket rock royal
    rush safe safety saint salt san sea select sensata service seven shift signature silver
    simply sirius six sky smart snap solar sonic sound south southern southwest space spirit
    sprouts square standard star state steel sterling stone strategy summit sun super superior
    sweet target team terra texas the three tidewater title total tower toll trade tractor
    travel tri trinity triumph true trust twin two ultra under union united unity universal
    urban valley value vertex victory viking village vintage virgin visa vista vital waste
    water wave west western white wolverine wolf world worthington xcel yellow york zoom zions
    alaska arizona atlanta austin baltimore banco bangkok beijing berkshire berlin brazil
    britain california canada carolina chicago chile china cincinnati colorado dakota dallas
    denver detroit deutsche dublin dutch england europe florida france georgia german germany
    greek hawaii hawaiian hong houston india indiana indonesia iowa ireland irish israel italy
    japan jersey kansas kentucky korea london madrid maine manhattan maryland mexico miami
    michigan milan minnesota missouri montana nevada norfolk norway ohio oklahoma oregon paris
    philadelphia portland quebec rome royal russia scotland seattle shanghai singapore spain
    swiss sydney taiwan tennessee tokyo toronto turkey utah vermont virginia washington
    wisconsin wyoming
    adam alan albert alex alexander allen anderson andrew anthony arthur baker bell ben
    benjamin bill bob brian brown carl carter charles chris clark dan daniel dave david davis
    dean donald douglas edward edwards eli eric evans frank fred gary george gordon graham
    grant harris henry howard jack jackson jacob jacobs jason jeff jim joe john johnson jones
    joseph kelly ken kevin larry lee lewis lloyd louis marcus mark marsh martin mary mason
    matthew max michael miller mitchell moore morgan morris murphy nelson norman oscar oliver
    owen parker paul peter philip phillip ralph raymond richard robert roberts robinson roger
    ross roy russell ryan sam samuel scott simon smith stanley stephen steve stewart sullivan
    taylor thomas thomson tim tom trump turner walt walter warren watson wells william
    williams wilson wright young
    archer arena bloom booking bridge bullish chime cipher circle cloud coin copper credo
    crypto diamond dragon echo falcon fire flow forge fuel galaxy gemini genius giant grab
    hero horizon impact infinity jet joy legend lemonade lemon link lion logic lucid lunar
    magic maple matrix micro mint monday moon nano net nexus olive opera orbit origin oxford
    palm panda pearl phoenix pixel plug progress pulse quantum radius rebel riot river root
    rover sage shell signal spark sprint spring storm stride swift tempo thunder tiger titan
    toast torch unit vector venture wonder zenith
""".split())
_FIRST_WORD_RE = re.compile(r"^[^A-Za-z0-9]*([A-Za-z0-9][A-Za-z0-9&'’-]*)")


def main_names(aliases: Iterable[str]) -> list[str]:
    """The company's MAIN name — the first word of each name it goes by ("Cisco" for
    "Cisco Systems", "Zscaler" for "Zscaler Inc", "Intel" for "Intel Corp") — when
    that word can only mean the company (owner, 2026-12-30). Accounts use the brand,
    the market data gives the legal name: the real @Cisco, @Zscaler and "Cisco Meraki"
    were switched off for not spelling "Cisco Systems" / "Zscaler Inc". An ``EVERYDAY``
    first word, or one under four letters that is not ``distinctive``, is no main
    name: nothing changes for that company."""
    from app.path_a.listen.names import distinctive
    out: list[str] = []
    for a in aliases:
        m = _FIRST_WORD_RE.match(" ".join(str(a or "").split()))
        if not m:
            continue
        w = m.group(1).rstrip("'’-&")
        for tail in ("'s", "’s"):
            if w.lower().endswith(tail):
                w = w[:-2]
        if w.lower() in EVERYDAY:
            continue
        if distinctive(w) or (len(w) >= 4 and w.isalpha()):
            out.append(w)
    return list(dict.fromkeys(out))


#: Without X's business check, the handle AND the display name must both be the main
#: name, on an account this large (ten times the ordinary floor).
MAIN_NAME_MIN_FOLLOWERS = 50_000
#: In every reason ``main_name_tie`` gives, and so in the row's mark: an account
#: accepted this way is never an anchor (``company_anchors``, ``verify``).
MAIN_NAME_WHY = "main name"
_MAIN_MARK_RE = re.compile(r"\[x:ok [^\]]*" + MAIN_NAME_WHY + r"[^\]]*\]")


def main_name_tie(user: Mapping[str, Any], aliases: Iterable[str], vt: str,
                  followers: int = 0) -> str:
    """Is this the company's account by its main name? Never by the bio — a bought
    blue check with "CEO @ Tesla" in its bio names no company it belongs to (reviewer,
    batch 3) — and never on a government check: a ministry or a city is not a company
    ("Ministry of Foreign Affairs, ROC (Taiwan)" for TSM). Two ways:

    - X's BUSINESS check, and the main name is the handle (@cisco) or stands in the
      display name ("Cisco Networking", "Cisco Meraki");
    - no business check: the handle IS the main name AND the display name carries it
      AND the account has ``MAIN_NAME_MIN_FOLLOWERS``. A handle alone proves nothing:
      nobody else has @toast, but that does not make it Toast Inc's — and the rows come
      from a model's list, whose wrong guess for a company's handle is its first word
      (reviewer, 2026-12-30).

    → what tied it ("" = nothing). Every reason carries ``MAIN_NAME_WHY``."""
    words = main_names(aliases)
    if not words or vt == "government":
        return ""
    handle = str(user.get("username") or "").strip().lstrip("@").lower()
    nm = {"name": user.get("name") or ""}
    for w in words:
        is_handle = bool(handle) and handle == w.lower()
        in_name = _names_match(nm, [w])
        if vt == "business" and (is_handle or in_name):
            return f"its {MAIN_NAME_WHY} {w} is its {'handle' if is_handle else 'display name'}"
        if is_handle and in_name and followers >= MAIN_NAME_MIN_FOLLOWERS:
            return f"its {MAIN_NAME_WHY} {w} is its handle and display name"
    return ""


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
               ticker: Optional[str] = None, sites: Sequence[str] = (),
               named: bool = True, anchors: Sequence[str] = (),
               now: Optional[datetime] = None) -> tuple[Optional[bool], str]:
    """One looked-up account against one row → (ok, reason). ``sites``: the company's
    own sites (``company_sites``) — a profile that links one is tied to the company.
    ``anchors``: the company's own accepted X accounts — the tie of a product's or a
    person's account (``company_tie``).
    ``named`` False = the company's name has not been read: a row that can only be
    judged by it gets (None, ``WAIT``) — not a verdict."""
    if not user:
        return False, "not found or suspended"
    if user.get("protected"):
        return False, "protected account"
    vt = str(user.get("verified_type") or "none").lower()
    try:
        followers = int(((user.get("public_metrics") or {}).get("followers_count")) or 0)
    except (TypeError, ValueError):
        followers = 0
    claims = check_identity and is_identity_label(label)
    site = _site_match(user, sites) if claims else ""
    # The follower floor is there because anybody can open an account and call it a
    # company's chief executive. X's organisation badge is the company's own proven
    # account saying "this one is ours": that account needs no crowd to vouch for it
    # (DDOG's CEO, 4,063 followers, 2026-12-28).
    vouched = bool(claims and badge_of(user, anchors))
    if vt not in TRUSTED_TYPES and followers < MIN_FOLLOWERS and not vouched:
        age = _age_days(user, now or _utcnow())
        small_own = (site and followers >= SITE_MIN_FOLLOWERS
                     and age >= SITE_MIN_AGE_DAYS
                     and _carries_company(user, site, aliases, ticker))
        # One of the company's people: no follower floor. In its place, the profile
        # itself has to say so — it links the company's site, or its bio gives a top
        # role at the company — and the account must not be new. The label alone is
        # the source map's guess: without this, an employee, a shareholder or a
        # customer who names the company would pass as its chief executive.
        person = claims and is_person_label(label)
        if person and age < PERSON_MIN_AGE_DAYS:
            return False, (f"{followers} followers < {MIN_FOLLOWERS} and the account is "
                           f"under {PERSON_MIN_AGE_DAYS // 365} years old")
        if person and not (site or says_role(user, aliases, ticker, anchors)):
            return False, (f"{followers} followers < {MIN_FOLLOWERS} and the profile "
                           "gives no role at the company")
        if not small_own and not person:
            return False, f"{vt} check, {followers} followers < {MIN_FOLLOWERS}"
    who = f"{user.get('name') or ''} {user.get('description') or ''}"
    if PARODY_RE.search(who):
        return False, "parody / fan / unofficial account"
    if INACTIVE_RE.search(str(user.get("description") or "")):
        return False, "the account says it is no longer active"
    if claims:
        if site:
            return True, f"{vt}, {followers} followers, links {site}"
        aliases = list(aliases)
        names = _strong_aliases(aliases)
        # An org-verified account (business / government — not a bought blue check)
        # whose display NAME carries the company name is the company, even for a
        # one-word name ("Tesla"). Only the name counts, never the bio.
        if vt in TRUSTED_TYPES:
            nm = {"name": user.get("name") or ""}
            weak = [a for a in aliases if len(" ".join(str(a or "").split())) >= 2]
            if weak and _names_match(nm, weak):
                return True, f"{vt}, {followers} followers"
        tie = company_tie(user, anchors) or main_name_tie(user, aliases, vt, followers)
        if tie:
            return True, f"{vt}, {followers} followers, {tie}"
        if not names and not ticker:
            return (False, "can't confirm company (no aliases to match)") if named else (None, WAIT)
        if not (_cashtag(user, ticker) or (names and _names_match(user, names))):
            if not named:
                return None, WAIT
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
                 reason: Callable[[], Optional[str]] = lambda: None,
                 monotonic: Callable[[], float] = _time.monotonic,
                 retry_s: float = LOOKUP_RETRY_S):
        self._mono = monotonic
        self.retry_s = retry_s
        self._failed_at: Optional[float] = None      # the last lookup that gave nothing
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
                if not self._fresh(mark[1]) or mark[1] < RULES_DAY:
                    pending.append(s)
        return usable, pending

    def switched_off(self, sources: Sequence[SourceRow], *, due_only: bool = True) -> list[SourceRow]:
        """The rows this check switched off (auto X, disabled, a "no" mark the owner
        has not taken over). ``due_only``: those to judge again now — the mark is
        older than ``cache_days`` or was made before ``RULES_DAY``."""
        out: list[SourceRow] = []
        for s in sources:
            if s.platform != "x" or s.origin == "manual" or s.enabled or by_hand(s.note):
                continue
            if getattr(s, "removed", False):          # removed by the owner: not ours
                continue
            mark = read_mark(s.note)
            if mark is None or mark[0] != "no":
                continue
            if not due_only or not self._fresh(mark[1]) or mark[1] < RULES_DAY:
                out.append(s)
        return out

    async def verify(self, rows: Sequence[SourceRow],
                     aliases_for: Callable[[str], Sequence[str]] = lambda t: (),
                     keep_going: Callable[[], bool] = lambda: True, *,
                     sites_for: Callable[[str], Sequence[str]] = lambda t: (),
                     can_fail: Callable[[str], bool] = lambda t: True,
                     anchors_for: Callable[[str], Sequence[str]] = lambda t: (),
                     force: bool = False, dry: bool = False) -> dict:
        """Look up the rows' handles (cache first, ≤ 100 a call), judge each row and
        record the result on it. ``sites_for``: a ticker's own sites (``company_sites``).
        ``can_fail(ticker)`` False = its company name has not been read: a row that
        needs the name waits (nothing recorded). ``anchors_for``: a ticker's own
        accepted company accounts (the rows judged here that pass as the company's
        are added: a new ticker's rows are all judged in one run). A switched-off row that passes is
        switched back on. After a lookup that gave nothing, no lookup is made for
        ``retry_s`` (``force`` — an admin's own request — tries once anyway).
        ``dry``: look up and judge, record nothing and count nothing — each result
        then also carries what was judged ("name", "badge", "followers"), so what a
        run would switch on can be read BEFORE it is written. The lookups are kept, so
        the run that follows makes none.
        Never raises. → {"checked", "rejected", "waiting",
        "stopped", "results": [{"ticker", "handle", "ok", "why", "was_on"}]}."""
        out: dict = {"checked": 0, "rejected": 0, "waiting": 0, "stopped": None, "results": []}
        try:
            handles = sorted({s.handle.strip().lstrip("@").lower() for s in rows})
            need = [h for h in handles
                    if h not in self._cache or not self._fresh(self._cache[h].at)]
            if need and not force and self.paused():
                out["stopped"] = self.last_error or "X lookup failed — waiting to retry"
                need = []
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
                    self._failed_at = self._mono()
                    break
                self.last_error = None
                self._failed_at = None
                now = self._clock()
                for h in need[i:i + BATCH]:
                    self._cache[h] = Check(user=got.get(h), at=now)
            day = self._clock().date()

            def judge(s: SourceRow, h: str, anchors: Sequence[str] = ()):
                desk = s.ticker == DESK
                aliases = [] if desk else list(aliases_for(s.ticker) or ())
                sites = [] if desk else list(sites_for(s.ticker) or ())
                return judge_user(self._cache[h].user, label=s.label, aliases=aliases,
                                  ticker=s.ticker, check_identity=not desk, sites=sites,
                                  named=desk or bool(can_fail(s.ticker)),
                                  anchors=anchors,
                                  now=self._clock())

            # the company's own accounts among these rows: judged first, on their own
            own: dict[str, set[str]] = {}
            for s in rows:
                h = s.handle.strip().lstrip("@").lower()
                if s.ticker == DESK or h not in self._cache or not is_company_label(s.label):
                    continue
                ok, why = judge(s, h)
                if ok and MAIN_NAME_WHY not in why and \
                        _own_proof(self._cache[h].user, sites_for(s.ticker) or ()):
                    own.setdefault(s.ticker, set()).add(h)
            for s in rows:
                h = s.handle.strip().lstrip("@").lower()
                if h not in self._cache:
                    continue
                anchors = () if s.ticker == DESK else sorted(
                    {str(a).strip().lstrip("@").lower() for a in anchors_for(s.ticker) or ()}
                    | own.get(s.ticker, set()))
                ok, why = judge(s, h, anchors)
                one = {"ticker": s.ticker, "handle": h, "ok": ok, "why": why,
                       "was_on": bool(s.enabled)}
                if dry:
                    u = self._cache[h].user or {}
                    one.update(name=u.get("name"), label=s.label,
                               badge=str(u.get("verified_type") or "none").lower(),
                               followers=(u.get("public_metrics") or {}).get("followers_count"))
                out["results"].append(one)
                if ok is None:                   # not a verdict: the row waits
                    out["waiting"] += 1
                    continue
                out["checked"] += 1
                if not ok:
                    out["rejected"] += 1
                if dry:
                    continue
                self.checked += 1
                if not ok:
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
            # a pass switches a row this check had switched off back on; an enabled
            # row's switch is not touched. ``was``: written only if the row is still
            # as it was judged — the owner may have switched it meanwhile.
            await fn(s.ticker, s.platform, s.handle,
                     note=with_mark(s.note, "ok" if ok else "no", day, why),
                     enabled=(None if s.enabled else True) if ok else False,
                     was=(bool(s.enabled), s.note))
        except Exception as e:                                    # noqa: BLE001
            log.warning("path_a.listen x check: save failed: %s", type(e).__name__)

    def paused(self) -> bool:
        """True for ``retry_s`` after a lookup that gave nothing."""
        return self._failed_at is not None and self._mono() - self._failed_at < self.retry_s

    def health(self) -> dict:
        return {"checked": self.checked, "rejected": self.rejected, "paused": self.paused(),
                "cached": len(self._cache), "last_error": self.last_error}
