"""Versioned Path A prompts (spec §7.3, §7.4, §7.5).

Every prompt here applies the Path B lessons of §7.5:

* **date-anchored** — "Today is Monday 2026-12-21 …" plus the current ET time;
* **explicit window** — "published after 2026-12-21 08:30 ET" (§7.3 step 1);
* each source asked for with **URL, publisher, publish time, verbatim quote**;
* **"nothing new" is a valid answer** (§7.3 step 4) — said in so many words;
* a **concrete cause ≤ 12 words**, never empty;
* **two calls** for grounded work: a short grounded prose note, then a strict-schema
  extract of that note (Gemini can't combine grounding with a response schema);
* **numbers come in as one prose line** written by code (``move_line``) — the LLM
  reads them, it never computes them (C5).

A prompt is a ``PromptSpec`` (version id + builders + extract schema). The version
id is logged with every call (§7.4), so a prompt is never edited in place: change it
→ add ``EXPLAIN_V2`` and let the scorecard decide.

Pure functions, no I/O, no Path B imports (C1).
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional, Sequence
from zoneinfo import ZoneInfo

from .contracts import EventType, NewsItem

ET = ZoneInfo("America/New_York")

#: Event types the extract may return — the §5C taxonomy, verbatim enum values.
EVENT_TYPE_VALUES: list[str] = [e.value for e in EventType]


# --------------------------------------------------------------------------- helpers

def to_et(dt: datetime) -> datetime:
    """``dt`` in US Eastern. Naive datetimes are taken to already be ET."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ET)
    return dt.astimezone(ET)


def day_label(now: datetime) -> str:
    """'Monday 2026-12-21' — the §7.5 date anchor."""
    d = to_et(now)
    return f"{d:%A} {d:%Y-%m-%d}"


def et_stamp(dt: datetime) -> str:
    """'2026-12-21 08:30 ET' — the §7.3 window wording."""
    return f"{to_et(dt):%Y-%m-%d %H:%M} ET"


def move_line(ticker: str, ret_pct: float, minutes: float, at: datetime, *,
              rel_volume: Optional[float] = None, session: str = "regular",
              sector_line: Optional[str] = None) -> str:
    """One prose line of numbers for the prompt — computed by code, read by the LLM.

    e.g. ``"TSLA moved +4.1 % in 6 minutes at 07:42 ET (pre-market), on 3.2× its
    normal volume."`` (spec §5A step 2; §7.5 last bullet).
    """
    sess = {"premarket": " (pre-market)", "after": " (after hours)"}.get(session, "")
    n = round(minutes)
    mins = f"{n} minute" + ("" if n == 1 else "s")
    s = f"{ticker} moved {ret_pct:+.1f} % in {mins} at {to_et(at):%H:%M} ET{sess}"
    if rel_volume is not None:
        s += f", on {rel_volume:.1f}× its normal volume"
    s += "."
    if sector_line:
        s += f" {sector_line.strip().rstrip('.')}."
    return s


# ------------------------------------------------------------------- extract schemas

#: The strict extract shape shared by every explain-type prompt, in a provider-
#: neutral subset; ``gemini_schema`` / ``openai_schema`` adapt it.
EXPLAIN_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "nothing_found": {"type": "boolean"},
        "cause": {"type": "string"},
        "event_type": {"type": "string", "enum": EVENT_TYPE_VALUES},
        "direction": {"type": "string", "enum": ["up", "down", "none"]},
        "novelty": {"type": "number"},
        "credibility": {"type": "number"},
        "sources": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "publisher": {"type": "string"},
                    "published_at": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["url", "publisher", "published_at", "quote"],
            },
        },
    },
    "required": ["nothing_found", "cause", "event_type", "direction",
                 "novelty", "credibility", "sources"],
}

#: S2 digest (one plain call over code-fetched, code-dated headlines; no grounding).
DIGEST_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "nothing_material": {"type": "boolean"},
        "sentiment": {"type": "string",
                      "enum": ["bullish", "bearish", "mixed", "neutral"]},
        "narrative": {"type": "string"},
        "cause": {"type": "string"},
        "key_items": {"type": "array", "items": {"type": "integer"}},
        "priced_in": {"type": "string"},
        "event_type": {"type": "string", "enum": EVENT_TYPE_VALUES},
    },
    "required": ["nothing_material", "sentiment", "narrative", "cause",
                 "key_items", "priced_in", "event_type"],
}


def _walk(schema: dict, fn: Callable[[dict], None]) -> dict:
    out = copy.deepcopy(schema)

    def rec(node: dict) -> None:
        fn(node)
        for sub in (node.get("properties") or {}).values():
            rec(sub)
        if isinstance(node.get("items"), dict):
            rec(node["items"])

    rec(out)
    return out


def gemini_schema(schema: dict) -> dict:
    """Gemini ``responseSchema``: OpenAPI subset + ``propertyOrdering``."""
    def fn(node: dict) -> None:
        if node.get("type") == "object" and node.get("properties"):
            node["propertyOrdering"] = list(node["properties"])
    return _walk(schema, fn)


def openai_schema(schema: dict) -> dict:
    """OpenAI strict ``json_schema``: every object closed, every property required."""
    def fn(node: dict) -> None:
        if node.get("type") == "object" and node.get("properties"):
            node["additionalProperties"] = False
            node["required"] = list(node["properties"])
    return _walk(schema, fn)


# ------------------------------------------------------------------- prompt contexts

@dataclass(frozen=True)
class ExplainCtx:
    """Inputs of the explain prompts. ``move_desc`` is code-written prose."""
    ticker: str
    move_desc: str            # one prose line from ``move_line`` (numbers by code)
    window_start: datetime    # only news published after this counts (§7.3)
    now: datetime             # the date anchor


@dataclass(frozen=True)
class DigestCtx:
    """S2: all last-24 h headlines for one ticker, sent together (spec §5 S2, R2)."""
    ticker: str
    items: Sequence[NewsItem]
    window_start: datetime
    now: datetime
    facts_line: str = ""      # optional code-written prose (pre-market %, gap, …)


@dataclass(frozen=True)
class ProbeCtx:
    """S4: one movers-map entry (spec §5 S4, §6)."""
    ticker: str
    entity: str               # "Elon Musk (@elonmusk, CEO)" / "NHTSA" / "EV tariffs"
    window_start: datetime
    now: datetime


@dataclass(frozen=True)
class PromptSpec:
    """A versioned prompt (§7.4). ``grounded`` is None for one-call (plain) prompts."""
    version: str
    kind: str                                  # explain | digest | probe
    grounded: Optional[Callable[..., str]]     # call 1: web-grounded prose note
    extract: Callable[..., str]                # call 2: strict schema (or the one call)
    schema: dict


# ------------------------------------------------------------------- shared wording

def _anchor(now: datetime) -> str:
    return (f"Today is {day_label(now)}. Times are US Eastern (ET); it is now "
            f"{et_stamp(now)}.")


def _window(window_start: datetime) -> str:
    return (f"ONLY news, filings or posts PUBLISHED AFTER {et_stamp(window_start)} "
            f"count. Anything older is background and must not be given as the cause.")


SOURCES_ASK = (
    "List up to 4 sources, one per line, as: URL | publisher | publish time (ISO 8601 "
    "with time zone, or 'unknown' — never guess) | a short verbatim quote from the "
    "page (≤ 30 words). Cite the original report, not a later re-write."
)

NOTHING_NEW = (
    "If nothing published in the window explains it, answer 'NOTHING NEW' and say "
    "what you checked — that is a valid, expected answer, not a failure. Do not "
    "stretch an old story to fit."
)

CONTINUATION = (
    "Do NOT assume a move mean-reverts. On a fresh, fundamental or sector-wide "
    "catalyst weight continuation; reserve 'fade' for thin, lone moves with no "
    "fresh news."
)

NO_MATH = ("The numbers above were computed for you; do not recompute, estimate or "
           "add numbers of your own.")


def _event_list() -> str:
    return ", ".join(v for v in EVENT_TYPE_VALUES if v != "none")


def _extract_rules() -> str:
    return (
        "Rules: `cause` is the concrete catalyst in ≤ 12 words, never empty (e.g. "
        "'FDA approves label expansion for lead drug'); when nothing new was found "
        "set nothing_found=true, event_type='none', direction='none', cause 'no new "
        "catalyst in window'. `event_type` is one of: " + _event_list() + ", or "
        "'none'. `direction` is what the NEWS implies for the stock (up/down/none), "
        "not what the price did. `novelty` 0–1: 1 = first report of this story, low "
        "= a repeat or follow-up of older news. `credibility` 0–1: 1 = company "
        "filing / press release / major wire, low = rumour or one unverified post. "
        "`sources`: copy each source from the note as written — url, publisher, "
        "published_at exactly as the note gives it ('unknown' if it says unknown), "
        "quote verbatim. Do not invent sources, URLs or times."
    )


# ------------------------------------------------------------------- EXPLAIN_V1

def explain_v1_grounded(ctx: ExplainCtx) -> str:
    """§5A step 2, call 1 — the fast 'why did it move' grounded note."""
    return (
        f"{_anchor(ctx.now)} You are a fast equities news desk. {ctx.move_desc} "
        f"{NO_MATH} Use web search to find WHY {ctx.ticker} moved. "
        f"{_window(ctx.window_start)} Check company press releases and filings, "
        f"major wires, analyst actions, regulators, and posts by key people. Write a "
        f"short note (≤ 100 words), decision-first: first line 'CAUSE: <the catalyst "
        f"in ≤ 12 words>', then 'TYPE: <one of {_event_list()}>', then 'NEWS "
        f"DIRECTION: up/down/none', then 'FIRST REPORT: yes/no/unclear', then one or "
        f"two sentences of why. {SOURCES_ASK} {NOTHING_NEW} {CONTINUATION}"
    )


def explain_v1_extract(note: str, ctx: ExplainCtx) -> str:
    """§5A step 2, call 2 — strict-schema extract of the call-1 note."""
    return (
        f"{_anchor(ctx.now)} From this news-desk note on {ctx.ticker} (window: "
        f"published after {et_stamp(ctx.window_start)}), extract the structured "
        f"read. {_extract_rules()}\nNOTE:\n{note}"
    )


EXPLAIN_V1 = PromptSpec("explain_v1", "explain", explain_v1_grounded,
                        explain_v1_extract, EXPLAIN_SCHEMA)


# ------------------------------------------------------------------- DIGEST_V1

def headline_lines(items: Sequence[NewsItem]) -> str:
    """Numbered '[i] <ET time> · <publisher> · <headline>' lines (code-dated)."""
    rows = []
    for i, it in enumerate(items, 1):
        when = et_stamp(it.published_at) if it.published_at else "time unknown"
        pub = it.sources[0].publisher if it.sources else ""
        rows.append(f"[{i}] {when} · {pub} · {it.headline.strip()}")
    return "\n".join(rows) if rows else "(no headlines)"


def digest_v1(ctx: DigestCtx) -> str:
    """S2 — every last-24 h headline sent TOGETHER for one summarised read (R2).

    One plain strict-schema call: the headlines are code-fetched and code-dated, so
    the window is enforced by what we send, not by the model.
    """
    facts = (f" Facts (computed for you, do not recompute): {ctx.facts_line.strip()}"
             if ctx.facts_line else "")
    return (
        f"{_anchor(ctx.now)} You are a fast equities news desk. Below are ALL "
        f"headlines on {ctx.ticker} published after {et_stamp(ctx.window_start)}, "
        f"numbered, with publish times.{facts} Read them as ONE story: `sentiment` "
        f"is the single summarised read across all of them; `narrative` ≤ 40 words; "
        f"`cause` is the catalyst that matters most in ≤ 12 words, never empty ('no "
        f"material news' if none); `key_items` are the numbers of the 3–5 headlines "
        f"that matter (fewer is fine); `priced_in` says in ≤ 15 words what the "
        f"market has likely absorbed already; `event_type` is one of "
        f"{_event_list()}, or 'none'. Repeats and re-writes of one story are ONE "
        f"item. 'Nothing material' is a valid answer (nothing_material=true). "
        f"{CONTINUATION}\nHEADLINES:\n{headline_lines(ctx.items)}"
    )


DIGEST_V1 = PromptSpec("digest_v1", "digest", None, digest_v1, DIGEST_SCHEMA)


# ------------------------------------------------------------------- PROBE_V1

def probe_v1_grounded(ctx: ProbeCtx) -> str:
    """S4 — 'since <last check>, did <person/regulator/theme> do anything?' (§5, §6)."""
    return (
        f"{_anchor(ctx.now)} Since {et_stamp(ctx.window_start)}, did {ctx.entity} "
        f"say, post, publish or do anything relevant to {ctx.ticker}? For posts on "
        f"x.com give the post URL. {_window(ctx.window_start)} Write a short note "
        f"(≤ 80 words), first line 'CAUSE: <what happened in ≤ 12 words>', then "
        f"'TYPE:', 'NEWS DIRECTION: up/down/none', 'FIRST REPORT: yes/no/unclear'. "
        f"{SOURCES_ASK} {NOTHING_NEW}"
    )


def probe_v1_extract(note: str, ctx: ProbeCtx) -> str:
    return (
        f"{_anchor(ctx.now)} From this note on {ctx.entity} and {ctx.ticker} (window: "
        f"published after {et_stamp(ctx.window_start)}), extract the structured "
        f"read. {_extract_rules()}\nNOTE:\n{note}"
    )


PROBE_V1 = PromptSpec("probe_v1", "probe", probe_v1_grounded, probe_v1_extract,
                      EXPLAIN_SCHEMA)


# ------------------------------------------------------------------- registry

PROMPTS: dict[str, PromptSpec] = {
    p.version: p for p in (EXPLAIN_V1, DIGEST_V1, PROBE_V1)}
DEFAULT_EXPLAIN = EXPLAIN_V1.version


def get_prompt(version: str) -> PromptSpec:
    """Look up a prompt by version id; the KeyError names the known versions."""
    try:
        return PROMPTS[version]
    except KeyError:
        raise KeyError(
            f"unknown prompt version {version!r}; known: {sorted(PROMPTS)}") from None
