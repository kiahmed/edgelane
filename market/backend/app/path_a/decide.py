"""The deterministic decision (spec §5A steps 3–4, §8.1, §8.2, §3 C5/C6).

`decide()` turns what arrived — the tape breakout, the "why did it move" call,
the normalised news items and the market regime — into a `Decision`: state,
direction, conviction 0–100, projected character, expected size and horizon,
plus plain-English reasons. Code computes every number; the LLM only supplied
evidence (what happened, when, how credible) upstream.

Rules (each one a setting in `DEFAULT_SETTINGS`):
- **Direction** = sign of the weighted sum of news, tape and regime (§8.1). The
  regime is weighted heavily (Path B's per-name LLM direction read was ~47 %);
  its weight drops only when a verified, fresh, stock-specific catalyst exists.
- **Conviction** = 100 × agreement × source quality × verified freshness × tape
  confirmation. **No verified fresh source → capped at 50** (C6, "story only").
- **Against the regime** only on a verified stock-specific catalyst; otherwise
  capped at 50 and never `go` (§8.1 (a)).
- **No findable news → no chase**: state at most `watch`, the default action is
  skip (§5A step 3; a fade idea needs golden-set proof first, so P0 has none).
- `go` = conviction ≥ 70 **and** the tape agrees **and** a verified fresh source
  backs it (§8.2, §17 "over-trading on noise").
- **Character** (§5A step 4): `impulse` / `trend_day` / `unclear`, from the event
  type's reaction profile (taxonomy.py) and how the tape has held so far.

Pure: no I/O, no clock reads (`now` is passed in), no Path B imports (C1).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Mapping, Optional, Sequence, Union
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from app.path_a.contracts import (
    Breakout, Decision, Direction, EventType, Explanation, GoldenCase, NewsItem,
    Source, State, Character, TapeFeatures,
)
from app.path_a.taxonomy import (
    ReactionProfile, can_trigger, default_profile, is_stock_specific,
    rescore_novelty, similarity,
)

RULE_VERSION = "decide-v1"
ET = ZoneInfo("America/New_York")

DEFAULT_SETTINGS: dict = {
    # --- state thresholds (§8.2)
    "go_threshold": 70,
    "watch_threshold": 50,
    # --- caps
    "unverified_cap": 50,            # C6: no verified fresh source
    "no_news_cap": 50,               # no findable news → story-less tape
    "against_regime_cap": 50,        # against the regime without a verified catalyst
    # --- evidence gates
    "min_relevance": 0.4,
    "min_credibility": 0.3,
    "min_novelty": 0.5,              # repeats can't trigger (§5C)
    "fresh_window_min": 60,          # a source must be published this recently…
    "overnight_fresh": True,         # …or, before `overnight_until`, since the prior 16:00 close
    "overnight_until": "10:30",
    # a source this far "in the future" is still accepted (live clocks drift). Lab
    # and replay runs must use 0 — replay timestamps are exact, so any skew is
    # look-ahead; decide_case() defaults it to 0.
    "clock_skew_min": 2,
    "code_dated_origins": ("feed", "webhook", "golden"),  # timestamps set by code, not the LLM
    "against_regime_min_credibility": 0.7,
    "dedupe_similarity": 0.5,        # explanation cause ≈ news headline → one story
    # --- direction weights (§8.1)
    "w_news": 1.0,
    "w_tape": 0.8,
    "w_regime": 1.0,                 # heavy: the board usually moves together
    "w_regime_with_catalyst": 0.3,   # a verified stock-specific catalyst may beat it
    "min_net": 0.15,                 # |weighted sum| below this → direction "none"
    # --- conviction factors
    "q_floor": 0.5,                  # source quality = q_floor + (1−q_floor)·credibility
    "q_no_news": 0.5,
    "fresh_decay": 0.2,              # freshness loses up to this much across the window
    "overnight_freshness": 0.9,      # fresh only by the overnight rule (after the prior close)
    "unverified_factor": 0.8,
    "t_floor": 0.5,                  # tape factor = t_floor + (1−t_floor)·strength
    "no_tape_factor": 0.6,
    "tape_conflict_factor": 0.25,
    "min_tape_strength": 0.3,        # below this the tape doesn't "agree" for go
    # --- tape strength ramps (TapeFeatures, §5B)
    "z_lo": 1.0, "z_hi": 3.0,        # |move_z| ramp
    "vol_lo": 1.0, "vol_hi": 3.0,    # rel_volume_premove ramp (rel_volume fallback)
    "vwap_min_pct": 0.2,             # |vwap distance| below this = neutral (0.5)
    "imb_full": 0.3,                 # signed imbalance at which the component is 1
    "sector_led_frac": 0.6,          # sector moved ≥ this share of the stock's move
    "day_size_lo": 1.5, "day_size_hi": 5.0,   # |% vs reference close| ramp (day-move route)
    # --- character projection (§5A step 4)
    "trend_threshold": 0.5,
    "impulse_threshold": 0.35,
    "trend_sustain_bonus": 0.2,      # the move held past a typical impulse, VWAP well behind
    "trend_vwap_min_pct": 1.0,
    "trend_volume_bonus": 0.1,
    "trend_volume_min": 3.0,
    "no_news_trend_penalty": 0.15,   # no-news moves tend to reverse
    "trend_move_mult": 1.5,
    "min_horizon_min": 5,
    "trend_horizon_cap_min": 390,
}


@dataclass(frozen=True)
class Evidence:
    """One news-side input after the gates (internal to the decision)."""
    label: str
    event_type: EventType
    sign: int                    # +1 up / −1 down
    weight: float                # credibility × novelty × relevance
    credibility: float
    verified_fresh: bool
    age_min: Optional[float]     # age of the freshest verified source, minutes


@dataclass(frozen=True)
class TapeRead:
    sign: int                    # +1 / −1 / 0
    strength: float              # 0 … 1
    sector_led: bool
    elapsed_min: float
    parts: dict


# ---------------------------------------------------------------- helpers ----

def _clip01(x: float) -> float:
    return 0.0 if x != x else max(0.0, min(1.0, x))   # NaN → 0


def _ramp(x: float, lo: float, hi: float) -> float:
    return _clip01((x - lo) / (hi - lo)) if hi > lo else float(x >= hi)


def _sign(d: Optional[str]) -> int:
    return 1 if d == "up" else -1 if d == "down" else 0


def _dir(sign: int) -> Direction:
    return "up" if sign > 0 else "down" if sign < 0 else "none"


def _minutes(a: datetime, b: datetime) -> Optional[float]:
    """(b − a) in minutes; None when the times can't be compared."""
    try:
        return (b - a).total_seconds() / 60.0
    except TypeError:
        return None


def _hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def fresh_window_start(now: datetime, settings: Optional[dict] = None) -> datetime:
    """Earliest publish time that still counts as *fresh* at `now` (§7.3, C6).

    Normally `now − fresh_window_min`. Before `overnight_until` ET (pre-market
    and the open) it reaches back to the previous weekday's 16:00 ET close, so
    an after-close earnings report still backs the next morning's move.
    Holidays are not modelled (a Monday after a holiday reaches to Friday).
    """
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    start = now - timedelta(minutes=s["fresh_window_min"])
    if not s["overnight_fresh"] or now.tzinfo is None:
        return start
    local = now.astimezone(ET)
    if local.time() >= _hhmm(s["overnight_until"]):
        return start
    day = local.date() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    prior_close = datetime.combine(day, time(16, 0), tzinfo=ET)
    return min(start, prior_close)


def source_is_fresh(published_at: Optional[datetime], now: datetime,
                    settings: Optional[dict] = None) -> bool:
    """Published inside the freshness window and not after `now` (+ skew)."""
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    if published_at is None:
        return False
    try:
        return (fresh_window_start(now, s) <= published_at
                <= now + timedelta(minutes=s["clock_skew_min"]))
    except TypeError:
        return False


def _freshest_verified_age(sources: Sequence[Source], now: datetime,
                           s: dict) -> Optional[float]:
    ages = [_minutes(src.published_at, now) for src in sources
            if src.verified and source_is_fresh(src.published_at, now, s)]
    ages = [max(0.0, a) for a in ages if a is not None]
    return min(ages) if ages else None


def _knowable(item: NewsItem, now: datetime, s: dict) -> bool:
    """Look-ahead guard: an item published after `now` didn't exist yet."""
    if item.published_at is None:
        return True
    try:
        return item.published_at <= now + timedelta(minutes=s["clock_skew_min"])
    except TypeError:
        return True


def news_evidence(item: NewsItem, now: datetime, settings: Optional[dict] = None
                  ) -> Optional[Evidence]:
    """A news item as evidence, or None when a gate drops it (§5C row 1, C6).

    Verified-fresh when a code-checked source is in the window, or when the
    item's own timestamp was set by code (`code_dated_origins`: provider feeds,
    the webhook, the golden set) and is in the window. LLM-search items need a
    verified source.
    """
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    sign = _sign(item.direction)
    if (sign == 0 or item.relevance < s["min_relevance"]
            or item.credibility < s["min_credibility"]
            or not can_trigger(item, {"min_novelty": s["min_novelty"]})
            or not _knowable(item, now, s)):
        return None
    age = _freshest_verified_age(item.sources, now, s)
    if (age is None and item.origin in s["code_dated_origins"]
            and source_is_fresh(item.published_at, now, s)):
        age = max(0.0, _minutes(item.published_at, now) or 0.0)
    return Evidence(
        label=f"news: {item.headline[:60]}", event_type=item.event_type,
        sign=sign, weight=item.credibility * item.novelty * item.relevance,
        credibility=item.credibility, verified_fresh=age is not None, age_min=age)


def explanation_evidence(ex: Optional[Explanation], now: datetime,
                         settings: Optional[dict] = None) -> Optional[Evidence]:
    """The 'why did it move' answer as evidence; None when missing/empty/stale."""
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    if ex is None or ex.error or ex.nothing_found:
        return None
    sign = _sign(ex.direction)
    if (sign == 0 or ex.event_type == EventType.NONE
            or ex.credibility < s["min_credibility"] or ex.novelty < s["min_novelty"]):
        return None
    age = _freshest_verified_age(ex.sources, now, s)
    return Evidence(
        label=f"explain: {ex.cause[:60]}", event_type=ex.event_type, sign=sign,
        weight=ex.credibility * ex.novelty, credibility=ex.credibility,
        verified_fresh=age is not None, age_min=age)


def normalise_url(url: str) -> str:
    """scheme://host/path — lower-case scheme and host, no query, no fragment,
    no trailing slash. Used to tell that two citations are the same article."""
    try:
        u = urlsplit((url or "").strip())
    except ValueError:
        return ""
    if not u.netloc:
        return ""
    return f"{u.scheme.lower()}://{u.netloc.lower()}{u.path.rstrip('/')}"


def _urls(sources: Sequence[Source]) -> set[str]:
    return {n for n in (normalise_url(src.url) for src in sources) if n}


def merge_explanation(evidence: list[Evidence], ex_ev: Evidence, cause: str,
                      items: Sequence[NewsItem], settings: Optional[dict] = None,
                      ex_sources: Sequence[Source] = ()) -> list[Evidence]:
    """Add the explanation without double-counting a story the news already holds.

    Same story = same direction AND (a shared source URL, normalised to
    scheme/host/path, OR the cause and headline share ≥ `dedupe_similarity` of
    their words). The two are then merged into one piece of evidence: the higher
    weight and credibility, verified if either was, the freshest age.
    """
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    by_label = {f"news: {it.headline[:60]}": it for it in items}
    ex_urls = _urls(ex_sources)
    for i, e in enumerate(evidence):
        it = by_label.get(e.label)
        if it is None or e.sign != ex_ev.sign:
            continue
        same_url = bool(ex_urls & _urls(it.sources))
        if not same_url and similarity(it.headline, cause) < s["dedupe_similarity"]:
            continue
        ages = [a for a in (e.age_min, ex_ev.age_min) if a is not None]
        merged = Evidence(
            label=e.label, event_type=e.event_type, sign=e.sign,
            weight=max(e.weight, ex_ev.weight),
            credibility=max(e.credibility, ex_ev.credibility),
            verified_fresh=e.verified_fresh or ex_ev.verified_fresh,
            age_min=min(ages) if ages else None)
        return evidence[:i] + [merged] + evidence[i + 1:]
    return evidence + [ex_ev]


def session_move_pct(f: TapeFeatures) -> Optional[float]:
    """% move vs the reference close (prior close; today's close after hours) —
    `TapeFeatures.session_ret_pct`; None when the tape engine couldn't tell."""
    v = f.session_ret_pct
    return None if v is None or v != v else float(v)


def read_tape(breakout: Optional[Breakout], settings: Optional[dict] = None,
              now: Optional[datetime] = None) -> Optional[TapeRead]:
    """Tape confirmation strength 0…1 from the breakout's features (§5B, §5C row 5).

    Two reads, one per detector route, and the stronger one counts:
    - **impulse** (mean of the available parts): |move_z| ramp, pre-move relative
      volume ramp (time-of-day relative volume as fallback), VWAP on the move's
      side, and signed buy/sell imbalance;
    - **day move / gap** (only when `session_ret_pct` is supplied and on the
      move's side): size vs the reference close ramp, volume, VWAP. A gap has no
      same-session pre-move window, so a small move_z doesn't veto it.
    Unknown inputs are left out instead of read as "against": imbalance only when
    trades exist (cum_delta ≠ 0 or large prints seen), volume only when a
    relative volume is > 0.
    """
    if breakout is None:
        return None
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    f = breakout.features
    sign = _sign(breakout.direction) or (1 if f.ret_pct > 0 else -1 if f.ret_pct < 0 else 0)
    common: dict[str, float] = {}
    vol = f.rel_volume_premove if f.rel_volume_premove and f.rel_volume_premove > 0 else f.rel_volume
    if vol and vol > 0:
        common["vol"] = _ramp(vol, s["vol_lo"], s["vol_hi"])
    vd = f.vwap_distance_pct * sign
    common["vwap"] = 0.5 if abs(f.vwap_distance_pct) < s["vwap_min_pct"] else float(vd > 0)
    parts = {"z": _ramp(abs(f.move_z), s["z_lo"], s["z_hi"]), **common}
    if f.cum_delta != 0 or f.large_print_share > 0:
        parts["imbalance"] = _clip01(f.buy_sell_imbalance * sign / s["imb_full"])
    strength = sum(parts.values()) / len(parts) if sign else 0.0
    sess = session_move_pct(f)
    if sign and sess is not None and sess * sign > 0:
        day = {"size": _ramp(abs(sess), s["day_size_lo"], s["day_size_hi"]), **common}
        day_strength = sum(day.values()) / len(day)
        parts["day_size"] = day["size"]
        if day_strength > strength:
            strength = day_strength
            parts["route"] = 1.0          # 1 = day-move read won, for the record
    move = sess if sess is not None else f.ret_pct
    sector_led = bool(
        f.sector_ret_pct is not None and move
        and f.sector_ret_pct * move > 0
        and abs(f.sector_ret_pct) >= s["sector_led_frac"] * abs(move))
    elapsed = _minutes(breakout.move_start, now or breakout.ts) or 0.0
    return TapeRead(sign, round(strength, 4), sector_led, max(0.0, elapsed), parts)


def _pick_profile(profile: Union[ReactionProfile, Mapping[EventType, ReactionProfile], None],
                  event_type: EventType) -> ReactionProfile:
    if isinstance(profile, ReactionProfile):
        return profile
    if profile:
        return profile.get(event_type) or default_profile(event_type)
    return default_profile(event_type)


def _minutes_to_close(now: datetime) -> Optional[float]:
    if now.tzinfo is None:
        return None
    local = now.astimezone(ET)
    close = datetime.combine(local.date(), time(16, 0), tzinfo=ET)
    return max(0.0, (close - local).total_seconds() / 60.0)


def project_character(profile: ReactionProfile, tape: Optional[TapeRead],
                      breakout: Optional[Breakout], news_backed: bool, direction: Direction,
                      now: datetime, settings: Optional[dict] = None
                      ) -> tuple[Character, float, int, list[str]]:
    """(character, expected_move_pct, horizon_min, reasons) — §5A step 4.

    Starts from the profile's trend-day rate; a move that has held past a typical
    impulse with price well beyond VWAP, and heavy volume that outlasted the
    impulse, lean trend day; no news leans impulse (no-news moves tend to reverse). Expected size is
    the profile's typical move or the move so far, whichever is bigger (× the
    trend multiplier on a trend day). Horizon: the rest of the impulse, or to the
    16:00 close on a trend day.
    """
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    why: list[str] = []
    if direction == "none" or (not news_backed and tape is None):
        return "unclear", round(profile.typical_move_pct, 2), max(
            s["min_horizon_min"], profile.impulse_min), ["character unclear: thin evidence"]
    score = profile.trend_day_rate
    if tape is not None and breakout is not None:
        f = breakout.features
        if (tape.elapsed_min >= profile.impulse_min
                and f.vwap_distance_pct * tape.sign >= s["trend_vwap_min_pct"]):
            score += s["trend_sustain_bonus"]
            why.append(f"held {tape.elapsed_min:.0f} min past a typical "
                       f"{profile.impulse_min}-min impulse")
        if (tape.elapsed_min >= profile.impulse_min
                and (f.rel_volume or 0) >= s["trend_volume_min"]):
            score += s["trend_volume_bonus"]      # heavy volume that outlasted the impulse
    if not news_backed:
        score -= s["no_news_trend_penalty"]
    if score >= s["trend_threshold"]:
        character: Character = "trend_day"
    elif score <= s["impulse_threshold"]:
        character = "impulse"
    else:
        character = "unclear"
    so_far = 0.0
    if breakout is not None:
        so_far = max(abs(breakout.features.ret_pct),
                     abs(session_move_pct(breakout.features) or 0.0))
    size = max(profile.typical_move_pct, so_far)
    if character == "trend_day":
        size *= s["trend_move_mult"]
        to_close = _minutes_to_close(now)
        horizon = int(min(s["trend_horizon_cap_min"],
                          to_close if to_close is not None else s["trend_horizon_cap_min"]))
        horizon = max(s["min_horizon_min"], horizon)
    elif character == "impulse":
        elapsed = tape.elapsed_min if tape is not None else 0.0
        horizon = int(max(s["min_horizon_min"], profile.impulse_min - elapsed))
    else:
        horizon = max(s["min_horizon_min"], profile.impulse_min)
    why.append(f"character {character} (trend score {score:.2f}, "
               f"{profile.event_type.value} profile, n={profile.n})")
    return character, round(size, 2), int(horizon), why


# --------------------------------------------------------------- decision ----

def decide(breakout: Optional[Breakout], explanation: Optional[Explanation],
           news: Sequence[NewsItem], regime: Optional[Direction],
           profile: Union[ReactionProfile, Mapping[EventType, ReactionProfile], None],
           now: datetime, settings: Optional[dict] = None) -> Decision:
    """The deterministic decision for one ticker at `now` (§5A 3–4, §8.1–§8.2).

    `profile` is one ReactionProfile, a {EventType: profile} map (the lead
    evidence's type is looked up), or None (defaults). `explanation.error` means
    research was unavailable: the decision runs on tape + news alone and that is
    *not* counted as "no news found".
    """
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    ticker = (breakout.ticker if breakout else explanation.ticker if explanation
              else news[0].ticker if news else "")
    reasons: list[str] = []

    # 1. evidence (novelty rule first: repeats can't trigger)
    pool = [n for n in news if not ticker or n.ticker.upper() == ticker.upper()]
    fresh_news = rescore_novelty(pool, now)
    evidence = [e for e in (news_evidence(n, now, s) for n in fresh_news) if e]
    ex_ev = explanation_evidence(explanation, now, s)
    if ex_ev:
        evidence = merge_explanation(evidence, ex_ev, explanation.cause, fresh_news, s,
                                     explanation.sources)
    if explanation is None or explanation.error:
        reasons.append("explain missing" + (f" ({explanation.error})"
                                            if explanation and explanation.error else ""))
    elif explanation.nothing_found:
        reasons.append("explain: nothing new found")
    dropped = len(pool) - sum(1 for e in evidence if e.label.startswith("news:"))
    if dropped:
        reasons.append(f"{dropped} news item(s) dropped (stale/repeat/irrelevant/undated)")
    news_backed = bool(evidence)

    # news signal: weight-averaged, each item scaled by its confidence
    # (credibility, × unverified_factor when no verified fresh source) — §8.1
    total_w = sum(e.weight for e in evidence)

    def _conf(e: Evidence) -> float:
        return e.credibility * (1.0 if e.verified_fresh else s["unverified_factor"])
    up_frac = (sum(e.weight * _conf(e) for e in evidence if e.sign > 0) / total_w
               if total_w else 0.0)
    dn_frac = (sum(e.weight * _conf(e) for e in evidence if e.sign < 0) / total_w
               if total_w else 0.0)
    news_net = up_frac - dn_frac
    news_sign = 1 if news_net > 0 else -1 if news_net < 0 else 0

    # 2. tape + regime
    tape = read_tape(breakout, s, now)
    tape_val = (tape.sign * tape.strength) if tape else 0.0
    if tape is not None and tape.sector_led:
        reasons.append("sector-led move (sector ETF moved with it)")
    reg_sign = _sign(regime)
    catalyst = [e for e in evidence
                if e.verified_fresh and e.sign == news_sign and news_sign != 0
                and is_stock_specific(e.event_type)
                and e.credibility >= s["against_regime_min_credibility"]]
    has_catalyst = bool(catalyst) and not (tape is not None and tape.sector_led)
    w_reg = s["w_regime_with_catalyst"] if has_catalyst else s["w_regime"]

    inputs = [s["w_news"] * up_frac, -s["w_news"] * dn_frac,
              s["w_tape"] * tape_val, w_reg * reg_sign]
    net = sum(inputs)
    d_sign = 1 if net >= s["min_net"] else -1 if net <= -s["min_net"] else 0
    direction = _dir(d_sign)

    # 3. conviction = agreement × source quality × verified freshness × tape
    mass = sum(abs(v) for v in inputs)
    agreement = sum(max(0.0, v * d_sign) for v in inputs) / mass if mass and d_sign else 0.0
    agreeing = [e for e in evidence if e.sign == d_sign]
    if agreeing:
        aw = sum(e.weight for e in agreeing)
        cred = sum(e.credibility * e.weight for e in agreeing) / aw if aw else 0.0
        quality = s["q_floor"] + (1 - s["q_floor"]) * cred
    else:
        quality = s["q_no_news"]
    verified = [e for e in agreeing if e.verified_fresh]
    if verified:
        # decay across the normal window; a source that is fresh only through
        # the overnight rule (after the prior close, before the market traded
        # it) gets a fixed factor instead of decaying for the whole night
        age = min(e.age_min or 0.0 for e in verified)
        if age <= s["fresh_window_min"]:
            freshness = 1.0 - s["fresh_decay"] * _clip01(age / max(1.0, s["fresh_window_min"]))
        else:
            freshness = s["overnight_freshness"]
    else:
        freshness = s["unverified_factor"]
    tape_agrees = bool(tape and d_sign and tape.sign == d_sign
                       and tape.strength >= s["min_tape_strength"])
    if tape is None or tape.sign == 0:
        tape_factor = s["no_tape_factor"]
    elif tape.sign == d_sign:
        tape_factor = s["t_floor"] + (1 - s["t_floor"]) * tape.strength
    else:
        tape_factor = s["tape_conflict_factor"]
        reasons.append("tape moves against the call")
    conviction = 100.0 * agreement * quality * freshness * tape_factor

    # 4. caps
    against_regime = bool(d_sign and reg_sign and d_sign != reg_sign)
    if not verified:
        conviction = min(conviction, s["unverified_cap"])
        if news_backed:
            reasons.append("no verified fresh source — story only (cap 50)")
    if not news_backed:
        conviction = min(conviction, s["no_news_cap"])
        if explanation is not None and explanation.error and not pool:
            reasons.append("no news evidence (research unavailable) — no chase (skip)")
        else:
            reasons.append("no findable news — no chase (skip)")
    if against_regime and not has_catalyst:
        conviction = min(conviction, s["against_regime_cap"])
        reasons.append(f"against the {regime} regime without a verified stock-specific catalyst")
    elif against_regime:
        reasons.append(f"against the {regime} regime on a verified stock-specific catalyst")
    elif d_sign and reg_sign == d_sign:
        reasons.append(f"with the {regime} regime")
    conv = int(round(max(0.0, min(100.0, conviction))))

    # 5. state (§8.2)
    if direction == "none":
        state: State = "quiet"
        conv = 0
    elif (conv >= s["go_threshold"] and tape_agrees and verified and news_backed
          and not (against_regime and not has_catalyst)):
        state = "go"
    elif conv >= s["watch_threshold"]:
        state = "watch"
    else:
        state = "quiet"

    # 6. character projection
    lead = max(agreeing, key=lambda e: e.weight).event_type if agreeing else (
        explanation.event_type if explanation and not explanation.error else EventType.NONE)
    prof = _pick_profile(profile, lead if news_backed else EventType.NONE)
    character, size, horizon, why = project_character(
        prof, tape, breakout, news_backed, direction, now, s)

    head = (f"{direction} {conv}: agreement {agreement:.2f} × quality {quality:.2f} × "
            f"freshness {freshness:.2f} × tape {tape_factor:.2f}")
    if verified:
        reasons.insert(0, f"verified fresh: {verified[0].label}")
    reasons.insert(0, head)
    reasons.extend(why)
    return Decision(ticker=ticker, ts=now, state=state, direction=direction,
                    conviction=conv, character=character, expected_move_pct=size,
                    horizon_min=horizon, reasons=reasons, rule_version=RULE_VERSION)


def decide_case(case: GoldenCase, breakout: Optional[Breakout] = None,
                explanation: Optional[Explanation] = None, *,
                profiles: Optional[Mapping[EventType, ReactionProfile]] = None,
                settings: Optional[dict] = None) -> Decision:
    """Lab helper (§7.4): decide one golden case on what was knowable.

    news = case.knowable, regime = case.regime, now = the breakout's detection
    time if replayed, else the move's start. Pass `profiles` learned on
    *training* cases only. `clock_skew_min` defaults to 0 here (replay times are
    exact). `case.event_type` is never read: it is labelled after the fact from
    post-move headlines — the profile comes from the knowable items' own types.
    """
    now = breakout.ts if breakout is not None else case.move_start
    lab = {"clock_skew_min": 0, **(settings or {})}
    d = decide(breakout, explanation, case.knowable, case.regime, profiles, now, lab)
    if not d.ticker:
        d.ticker = case.ticker
    return d
