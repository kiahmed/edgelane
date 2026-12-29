"""Which of a ticker's listed sources are actually read (owner, 2026-12-24).

The source map lists where a company's news is first published: X accounts, press
wires, the investor-relations page, other web pages. Only some of those have a
listener behind them, so a ticker can look well covered while most of its news would
reach us through X alone. This module says, for each listed source:

    live    a listener reads it
    listed  it is on file, but no listener reads that kind of source
    held    it is meant to be read but is not right now (over the X account limit,
            the listener is off / down / has no key, the ticker is not watched)
    off       switched off by hand
    rejected  switched off by the automatic X account check (the reason is shown;
              switching it on by hand follows it anyway)
    na        does not apply to this ticker (a fund has no SEC company filings)
    reference kept on file but not meant to be read: the company's own pages —
              its investor-relations page, and a web page the source map listed
              (``x_verify.is_company_page``; owner, 2026-12-25). A web page added
              by hand is somebody's wish to have it read: ``listed``, a fault.

``listed`` and ``held`` are FAULTS (owner, 2026-12-24: a source that is switched on
and not read must show as an error, not as a quiet label): the page marks the row,
the ticker and the page's warning list, each with the reason. ``off``, ``rejected``,
``na`` and ``reference`` are not faults.

Why a company's pages are ``reference`` and not a fault (owner, 2026-12-25). No
listener reads them and none is planned: a listed company's material news usually goes
out on a newswire and in an SEC filing at the same moment, which are read; its own page
repeats that, and many company sites refuse automated readers. The rows are kept
because the X account check can use them as the company's own website
(``x_verify.company_sites``; not a shared host, not a site two tickers share). So
"switched on and not read" is the intended state,
not something to fix — and showing it as a fault on every ticker hid the real ones.

A fault marked ``transient`` shows on its row but is not counted on the ticker button
or in the page's warning line: it either passes by itself within minutes (a new X
account waiting for its check or for the next rules sync, a feed that timed out once)
or the listener's own pill already shows it (the listener is down / off / has no key).
Counting those made the warning flap on every reconnect (review 2026-12-24).

plus when it last delivered something for the ticker, and the feeds that are read for
every watched ticker without a source row (the news feed by ticker symbol, SEC
filings, the press wires' general feeds).

Pure: the service hands in the rows, the listeners and the last deliveries. Nothing
here changes what is listened to. Admin Listeners page only.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional, Sequence

from app.path_a.listen.models import SourceRow
from app.path_a.listen.x_verify import is_company_page

LIVE, LISTED, OFF, HELD, NA, REJECTED = "live", "listed", "off", "held", "na", "rejected"
REFERENCE = "reference"
#: Switched on, and not read.
FAULTS = frozenset({LISTED, HELD})
#: How far back "last delivery" looks (items are cleaned up after 90 days).
LOOKBACK_DAYS = 30

#: A listener in one of these states delivers nothing now: state → what to say.
_NOT_DELIVERING = {
    "off": "is switched off",
    "no_key": "has no key",
    "key_rejected": "has a key the provider rejects",
    "no_credit": "is out of credit",
    "down": "is down right now (it reconnects by itself)",
    "capped": "has reached today's limit",
    "cap": "has reached today's limit",
}
#: Listener key → how the page names it.
_LISTENER_NAME = {"x": "The X listener", "wires": "The wire listener",
                  "edgar": "The SEC filings listener", "benzinga": "The news feed",
                  "repos": "The repo watch"}
#: Source platforms nobody reads, and how to say so (a fault).
_UNREAD = {
    "ir": "Investor-relations pages are not read by any listener.",
    "web": "Web pages are not read by any listener.",
    "rss": "Custom RSS feeds are not read by any listener.",
    "stocktwits": "StockTwits is not read by any listener.",
}
#: The company's own pages: kept for reference, not read for news (not a fault).
#: The page tells this note from a fault by its first words ("Kept as").
REFERENCE_TEXT = ("Kept as the company's own website: the X account check can use it to "
                  "recognise the company's accounts. Not read for news — press releases "
                  "usually reach us through the newswires and SEC filings.")
#: Wire feeds that exist but refuse automated readers (not worked around).
_WIRE_BLOCKED = {"globenewswire": "This wire refuses automated readers, so it is not read."}
NOT_IN_RULES = "Not in the X stream's rules yet."
#: The X account check's "no" mark in a row note (x_verify.with_mark) → its reason.
_REJECT_RE = re.compile(r"\[x:no \d{4}-\d{2}-\d{2}\s*([^\]]*)\]")
#: Feed name → display name, for the feeds read without a source row.
_WIRE_DISPLAY = {"prnewswire": "PR Newswire", "businesswire": "Business Wire"}


def norm(s: Any) -> str:
    """'Business Wire' / 'businesswire' / '@Moderna_TX' → one comparable key."""
    return re.sub(r"[^a-z0-9_]", "", str(s or "").lower())


def last_heard(rows: Optional[Iterable[Mapping]]) -> Optional[dict[tuple[str, str], str]]:
    """Stored items (platform, author, heard_at) → {(platform, author key): newest
    heard_at, ISO}. An item with no author counts for its platform only
    (key ``(platform, "")``, which every item also feeds). None in → None (unknown)."""
    if rows is None:
        return None
    out: dict[tuple[str, str], str] = {}
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        at, p = r.get("heard_at"), str(r.get("platform") or "")
        if not at or not p:
            continue
        at = at.isoformat() if isinstance(at, datetime) else str(at)
        for key in {(p, ""), (p, norm(r.get("author")))}:
            if key not in out or _later(at, out[key]):
                out[key] = at
    return out


def _later(a: str, b: str) -> bool:
    try:
        return datetime.fromisoformat(a) > datetime.fromisoformat(b)
    except (TypeError, ValueError):
        return a > b


def _listener_block(key: str, states: Mapping[str, str]) -> Optional[str]:
    """Why this listener delivers nothing now, or None when it does (or will, once
    the listening window opens)."""
    if key not in states:
        return f"{_LISTENER_NAME.get(key, 'The listener')} is not running."
    why = _NOT_DELIVERING.get(str(states.get(key) or ""))
    return f"{_LISTENER_NAME.get(key, 'The listener')} {why}." if why else None


def _wire_feeds(listeners: Mapping[str, Any]) -> dict[str, tuple[str, Optional[str]]]:
    """Feed key → (feed name, its last poll's state) of every wire feed the wire
    listener polls. State: "ok", an error ("HTTP 403", "ReadTimeout") or None (not
    polled yet)."""
    lst = listeners.get("wires")
    fn, st = getattr(lst, "feed_names", None), getattr(lst, "feed_states", None)
    try:
        names = tuple(fn()) if fn is not None else ()
    except Exception:                                             # noqa: BLE001
        names = ()
    try:
        states = dict(st()) if st is not None else {}
    except Exception:                                             # noqa: BLE001
        states = {}
    return {norm(n): (str(n), states.get(n)) for n in names if norm(n)}


def _feed_fault(state: Optional[str]) -> Optional[dict]:
    """A polled feed whose last poll failed → its held label, else None. A refusal
    (HTTP 4xx) stays until it clears; anything else (a timeout) is transient."""
    if state in (None, "ok"):
        return None
    refused = str(state).startswith("HTTP 4")
    return _one(HELD, f"This wire's feed is {'refusing us' if refused else 'not answering'} "
                      f"({state}), so it is not read right now.", transient=not refused)


def _one(state: str, text: str, last_at: Optional[str] = None, *,
         transient: bool = False) -> dict:
    out = {"state": state, "text": text, "last_at": last_at}
    if transient:
        out["transient"] = True
    return out


def _x_caveat(listeners: Mapping[str, Any]) -> str:
    """X did not accept every stream rule: a followed account may not be."""
    try:
        bad = bool(getattr(listeners.get("x"), "rule_problems", None))
    except Exception:                                             # noqa: BLE001
        bad = False
    return (" X did not accept every stream rule at the last sync, so this account may "
            "not be followed until the next one.") if bad else ""


def source_coverage(s: SourceRow, *, watched: bool, listeners: Mapping[str, Any],
                    states: Mapping[str, str], dropped: Iterable[str] = (),
                    last: Optional[Mapping[tuple[str, str], str]] = None,
                    x_cap: Optional[int] = None,
                    x_targets: Optional[Mapping[str, Iterable[str]]] = None,
                    pending: Iterable[tuple[str, str]] = ()) -> dict:
    """→ {state, text, last_at[, transient]} for one source row of a ticker.

    ``x_targets``: X handle → the tickers it is followed FOR (``Targets.x_handles``).
    An account followed for another ticker, or for the market desk, is not read for
    this one. None = not known (the check is skipped). ``pending``: (ticker, handle)
    of the X rows still waiting for their account check."""
    last = last or {}
    p = s.platform
    if not s.enabled:
        m = _REJECT_RE.search(s.note or "") if p == "x" else None
        if m and not m.group(1).strip().startswith("by hand"):
            why = m.group(1).strip() or "it did not pass"
            return _one(REJECTED, f"Switched off by the automatic X account check: {why}. "
                                  "Switch it on to follow it anyway.")
        return _one(OFF, "Switched off by hand.")
    if is_company_page(s):
        return _one(REFERENCE, REFERENCE_TEXT)
    if p == "github":
        # a market-desk source, read round the clock by the repo watch (repo_watch.py)
        at = last.get(("github", norm(s.handle)))
        block = _listener_block("repos", states)
        if block:
            return _one(HELD, block, at, transient=True)
        return _one(LIVE, "Read by the repo watch: every repository it newly publishes.", at)
    if p in _UNREAD:
        return _one(LISTED, _UNREAD[p])
    if not watched:
        return _one(HELD, "The ticker is not watched, so nothing is read for it.")
    if p == "x":
        h = norm(str(s.handle).lstrip("@"))
        at = last.get(("x", h))
        if f"{s.ticker}:@{h}" in set(dropped):
            lim = f" of {x_cap}" if x_cap else ""
            return _one(HELD, f"Over the limit{lim} X accounts, so it is not followed.", at)
        mapped = x_targets is None or s.ticker in set(x_targets.get(h) or ())
        if not mapped:
            if (s.ticker, h) in set(pending):
                return _one(HELD, "Waiting for its X account check; it is followed once "
                                  "the check passes.", at, transient=True)
            return _one(HELD, NOT_IN_RULES, at, transient=True)
        block = _listener_block("x", states)
        if block:
            return _one(HELD, block, at, transient=True)
        follows = getattr(listeners.get("x"), "follows", None)
        try:
            ok = bool(follows(h)) if follows is not None else True
        except Exception:                                         # noqa: BLE001
            ok = True
        if not ok:
            return _one(HELD, NOT_IN_RULES, at, transient=True)
        return _one(LIVE, "Followed on the X stream: every post is read."
                    + _x_caveat(listeners), at)
    if p == "wire":
        key = norm(s.handle)
        feeds = _wire_feeds(listeners)
        if key not in feeds:
            return _one(LISTED, _WIRE_BLOCKED.get(key, "This wire's feed is not read."))
        at = last.get(("wire", key))
        block = _listener_block("wires", states)
        if block:
            return _one(HELD, block, at, transient=True)
        bad = _feed_fault(feeds[key][1])
        if bad:
            return {**bad, "last_at": at}
        return _one(LIVE, "Read from the wire's general feed; a release is matched by "
                          "its exchange tag or the company name.", at)
    if p in ("edgar", "benzinga"):
        at = last.get((p, ""))
        block = _listener_block(p, states)
        if block:
            return _one(HELD, block, at, transient=True)
        return _one(LIVE, "SEC filings are read by company number." if p == "edgar"
                    else "Read from the news feed by ticker symbol.", at)
    return _one(LISTED, "No listener reads this kind of source.")


def always_read(ticker: str, sources: Sequence[SourceRow], *, watched: bool,
                listeners: Mapping[str, Any], states: Mapping[str, str],
                last: Optional[Mapping[tuple[str, str], str]] = None) -> list[dict]:
    """The feeds read for every watched ticker without a source row:
    [{key, name, state, text, last_at}]. A wire the ticker already lists as a source
    is left out (its row carries the label)."""
    last = last or {}
    out: list[dict] = []

    def add(key: str, name: str, listener: str, text: str, at: Optional[str],
            feed_state: Optional[str] = None) -> None:
        if not watched:
            got = _one(HELD, "The ticker is not watched.", at)
        elif (block := _listener_block(listener, states)):
            got = _one(HELD, block, at, transient=True)
        elif (bad := _feed_fault(feed_state)):
            got = {**bad, "last_at": at}
        else:
            got = _one(LIVE, text, at)
        out.append({"key": key, "name": name, **got})

    add("benzinga", "Benzinga", "benzinga",
        "Every headline the news feed tags with the ticker.", last.get(("benzinga", "")))
    covers = getattr(listeners.get("edgar"), "covers", None)
    try:
        known = covers(ticker) if covers is not None else None
    except Exception:                                             # noqa: BLE001
        known = None
    if known is False and watched:
        out.append({"key": "edgar", "name": "SEC filings", **_one(
            NA, "No SEC company number is known for this ticker (funds and some foreign "
                "companies file none).")})
    else:
        add("edgar", "SEC filings", "edgar",
            "8-K filings, by the company's SEC number.", last.get(("edgar", "")))
    # a wire row that is switched off does not stop the wire's general feed, which
    # is read for every watched ticker: the feed is still shown here
    listed = {norm(s.handle) for s in sources if s.platform == "wire" and s.enabled}
    for key, (name, state) in sorted(_wire_feeds(listeners).items()):
        if key in listed:
            continue
        add(f"wire:{name}", _WIRE_DISPLAY.get(key, name), "wires",
            "The wire's general feed; a release is matched by its exchange tag or the "
            "company name.", last.get(("wire", key)), feed_state=state)
    return out


def ticker_coverage(ticker: str, sources: Sequence[SourceRow], *, watched: bool,
                    listeners: Mapping[str, Any], states: Mapping[str, str],
                    dropped: Iterable[str] = (),
                    last: Optional[Mapping[tuple[str, str], str]] = None,
                    x_cap: Optional[int] = None,
                    x_targets: Optional[Mapping[str, Iterable[str]]] = None,
                    pending: Iterable[tuple[str, str]] = ()) -> tuple[list[dict], dict]:
    """→ (one coverage dict per source row, in order; the ticker's summary
    {live, listed, off, held, rejected, reference, not_read, last_known, lookback_days,
    feeds})."""
    dropped, pending = tuple(dropped), tuple(pending)
    rows = [source_coverage(s, watched=watched, listeners=listeners, states=states,
                            dropped=dropped, last=last, x_cap=x_cap, x_targets=x_targets,
                            pending=pending) for s in sources]
    summary: dict = {k: sum(1 for r in rows if r["state"] == k)
                     for k in (LIVE, LISTED, OFF, HELD, REJECTED, REFERENCE)}
    summary.update(not_read=summary[LISTED] + summary[HELD],
                   last_known=last is not None, lookback_days=LOOKBACK_DAYS,
                   feeds=always_read(ticker, sources, watched=watched, listeners=listeners,
                                     states=states, last=last))
    return rows, summary


def unread_platforms() -> tuple[str, ...]:
    """Source kinds no listener reads (the page marks them in its add form)."""
    return tuple(sorted(_UNREAD))


def not_read_text(rows: Iterable[Mapping]) -> Optional[str]:
    """Why a source just added will not be read (None when it will be): a settled
    fault's reason, or the reference-only note."""
    rows = list(rows)
    bad = settled_faults(rows) or [r for r in rows if r.get("state") == REFERENCE]
    return str(bad[0]["text"]) if bad else None


def settled_faults(rows: Iterable[Mapping]) -> list[Mapping]:
    """The faults that count on the ticker button and in the warning line: switched
    on, not read, and not ``transient``."""
    return [r for r in rows if r.get("state") in FAULTS and not r.get("transient")]


def fault_warning(per_ticker: Mapping[str, Sequence[Mapping]]) -> Optional[str]:
    """One line for the page's warning list: how many sources are switched on but
    not read, and why. ``per_ticker``: ticker → its rows' coverage dicts. None when
    every switched-on source is read (transient faults are not counted)."""
    reasons: dict[str, int] = {}
    tickers = 0
    for rows in per_ticker.values():
        bad = settled_faults(rows)
        tickers += 1 if bad else 0
        for r in bad:
            why = str(r.get("text") or "not read").rstrip(".")
            reasons[why] = reasons.get(why, 0) + 1
    n = sum(reasons.values())
    if not n:
        return None
    top = sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))
    shown = "; ".join(f"{c} × {why}" for why, c in top[:4])
    more = f"; and {len(top) - 4} more reasons" if len(top) > 4 else ""
    return (f"{n} source{'s' if n != 1 else ''} on {tickers} ticker"
            f"{'s' if tickers != 1 else ''} switched on but NOT read — {shown}{more}. "
            "Open a ticker to see which.")
