"""Overnight catalyst + premium combiner — pure, deterministic (docs/
docs/simmer_path_b_spec.md §0).

Produces the final overnight call from THREE deterministic inputs:
  * the premium engine's own call + trends (simmer_premium_tracker) — price/
    premium confirmation,
  * the LLM catalyst read (sustain / deserved / sentiment / its own call) — the
    "why it moved / will it hold" signal,
  * the RelativeQs crowd tag.

The LLM NEVER computes a number here and NEVER sizes/prices a trade — it only
supplies a side + a sustain probability the combiner weighs. Two policies:

  * conservative (`promote=False`, Simmer's "catalyst never promotes"): the
    premium call is the gate. The catalyst can only CONFIRM it (raise
    confidence), VETO a side conflict (→ wait), or trim confidence when unsure.
    It can never turn a premium wait/skip into a trade.
  * blended (`promote=True`): additionally lets a HIGH-confidence, trend-agreeing
    catalyst promote a premium `wait`/`skip` into a directional sell — for the
    down-gap case where the premium engine is too timid to commit.

Pure function of its inputs → fully unit-testable. No network, no DB.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

_SIDES = ("sell_bear_call", "sell_bull_put")
_PROMOTE_MIN_CONF = 70
_PROMOTE_SUSTAIN = ("extend", "hold_to_close")


def combine(premium: dict, catalyst: Optional[dict], *, promote: bool = False) -> dict[str, Any]:
    """premium: {call, premium_trend, underlying_trend, confidence}. catalyst:
    {call, sustain, confidence, deserved, web_social_sentiment} or None (no LLM
    read yet → fall straight back to the premium call). Returns {call, confidence,
    source, reasons}."""
    pcall = str(premium.get("call") or "wait")
    pconf = int(premium.get("confidence") or 0)
    if not catalyst:
        return {"call": pcall, "confidence": pconf, "source": "premium_only",
                "reasons": ["no catalyst read"]}

    ccall = str(catalyst.get("call") or "wait")
    cconf = int(catalyst.get("confidence") or 0)
    sustain = str(catalyst.get("sustain") or "")
    reasons: list[str] = []

    # 1) both name the same side → confirmed; blend + a small agreement bonus.
    if pcall in _SIDES and ccall == pcall:
        reasons.append(f"premium and catalyst agree on {pcall}")
        return {"call": pcall, "confidence": min(100, (pconf + cconf) // 2 + 10),
                "source": "agree", "reasons": reasons}

    # 2) both committed but to OPPOSITE sides → never trade into the conflict.
    if pcall in _SIDES and ccall in _SIDES and ccall != pcall:
        reasons.append(f"premium {pcall} vs catalyst {ccall} conflict — stand down")
        return {"call": "wait", "confidence": 30, "source": "conflict", "reasons": reasons}

    # 3) premium is neutral (wait/skip).
    if pcall in ("wait", "skip"):
        if promote and ccall in _SIDES and cconf >= _PROMOTE_MIN_CONF and sustain in _PROMOTE_SUSTAIN:
            reasons.append(f"premium {pcall}; catalyst promotes {ccall} "
                           f"(conf {cconf}, sustain {sustain})")
            return {"call": ccall, "confidence": max(0, cconf - 10),
                    "source": "catalyst_promote", "reasons": reasons}
        reasons.append(f"premium {pcall}; catalyst not strong enough to promote")
        return {"call": pcall, "confidence": pconf, "source": "premium_hold", "reasons": reasons}

    # 4) premium committed, catalyst unsure (wait/skip) → keep the premium call but
    #    trim confidence (the catalyst couldn't corroborate it).
    reasons.append(f"premium {pcall}; catalyst unsure ({ccall}) — confidence trimmed")
    return {"call": pcall, "confidence": max(0, pconf - 20),
            "source": "premium_catalyst_unsure", "reasons": reasons}


# ── Phase A: premium-is-master drift override (docs/simmer_path_b_spec.md) ──
_SIDE_OPPOSITE = {"sell_bear_call": "sell_bull_put", "sell_bull_put": "sell_bear_call"}

# Calibrated defaults (DB-held in the `overnight_drift` settings section; grade them
# against simmer_overnight_analysis, don't fiddle by hand). `flip_ratio` is how far the
# toward-move premium must travel vs its 09:25 baseline (mean ratio) before a FROZEN
# scored call is allowed to flip — deliberately ABOVE the premium engine's own 0.08
# dead-band so an intraday scored flip needs real, not marginal, divergence.
DRIFT_DEFAULTS = {"enabled": True, "flip_ratio": 0.12, "require_underlying": True,
                  "min_premium_conf": 45, "reclaim_frac": 0.6, "skew_flip": 0.10}


def _with_gap(call: str, dir_: Any) -> Optional[bool]:
    """Does this call want the overnight gap to HOLD? bear-call on a gap down and
    bull-put on a gap up do; the two fade calls (bull-put on a gap down, bear-call on
    a gap up) want it to stop. None when the direction is unknown."""
    d = str(dir_ or "").lower()
    if d not in ("up", "down") or call not in _SIDES:
        return None
    return (call == "sell_bear_call") == (d == "down")


def _leading_against(call: str, live_premium: dict, cfg: dict) -> bool:
    """Is price / two-sided skew already turning AGAINST `call`, ahead of the premium
    verdict? For a with-gap call that is the gap being reclaimed or the reversal side
    being bid. For a fade call it is the mirror image: the gap side being bid again."""
    retraced, skew = live_premium.get("gap_retraced"), live_premium.get("skew_shift")
    if _with_gap(call, live_premium.get("dir")) is False:
        return skew is not None and float(skew) <= -float(cfg["skew_flip"])
    return ((retraced is not None and float(retraced) >= float(cfg["reclaim_frac"]))
            or (skew is not None and float(skew) >= float(cfg["skew_flip"])))


def _tape_allows(call: str, live_premium: dict) -> bool:
    """The `require_underlying` check: the stock must not be moving against the side we
    would flip TO. Direction-aware: a gap-down name still falling ("extending") supports
    a bear-call, so it must not block a bull-put → bear-call flip."""
    utrend = live_premium.get("underlying_trend")
    if _with_gap(call, live_premium.get("dir")) is True:
        return utrend in ("extending", "holding")
    return utrend in ("retracing", "holding")


def reactive_call(frozen: dict, live_premium: dict, *, drift_cfg: dict | None = None) -> dict[str, Any]:
    """Premium-is-master override. The scored call (`combiner.final`) freezes at
    10:00 so the bake-off isn't contaminated by late-session premiums — but that
    same freeze is exactly what leaves a name stuck on its pre-market/09:25 read
    when the tape turns against it intraday. This recomputes a SEPARATE, never-frozen
    user-facing call each refresh from the LIVE premium verdict:

      * live premium AGREES with / is quiet on the frozen call → hold the frozen call.
      * live premium MATERIALLY contradicts it (opposite side, or a reversing+collapsing
        `skip`) past `flip_ratio` AND, if required, the underlying retracing → premium
        CANCELS the stale catalyst/pre-market read and the call flips to the tape.
      * contradiction present but NOT yet material → stand down to `wait` (don't keep
        holding a decaying thesis, don't commit to the flip on a wiggle either).

    Pure fn: `frozen` = {call, confidence}; `live_premium` = a simmer_premium_tracker
    verdict {call, premium_trend, underlying_trend, confidence, mean_ratio}."""
    cfg = {**DRIFT_DEFAULTS, **(drift_cfg or {})}
    fcall = str(frozen.get("call") or "wait")
    fconf = int(frozen.get("confidence") or 0)
    base = {"call": fcall, "confidence": fconf, "source": "frozen_hold", "reasons": []}
    if not cfg.get("enabled"):
        return {**base, "source": "disabled"}

    lcall = str(live_premium.get("call") or "wait")
    lconf = int(live_premium.get("confidence") or 0)
    ratio = live_premium.get("mean_ratio")
    utrend = live_premium.get("underlying_trend")
    retraced = live_premium.get("gap_retraced")       # leading: price reclaiming the gap
    skew = live_premium.get("skew_shift")             # leading: opposite side bid up vs toward

    # Only a FROZEN directional call can go stale; a frozen wait/skip has nothing to
    # protect, so just surface the live premium read.
    if fcall not in _SIDE_OPPOSITE:
        return {"call": lcall, "confidence": lconf, "source": "premium_live",
                "reasons": ["no committed scored call to protect — tracking live premium"]}

    # Leading reversal: price or the two-sided option skew is already turning against the
    # call — fires before the toward-side premium has fully deflated (the
    # fast-news-reversal case the magnitude bar misses).
    leading = _leading_against(fcall, live_premium, cfg)

    # The live premium still names the SAME side. Hold — UNLESS price/skew are already
    # reversing ahead of the verdict, in which case stand down early (don't wait for
    # the premium verdict to catch up — that's what made it late before).
    if lcall == fcall:
        if leading:
            return {"call": "wait", "confidence": 30, "source": "premium_leading_standdown",
                    "reasons": [f"{fcall} still named, but price/skew turning "
                                f"(retraced {retraced}, skew {skew}) — stand down early"]}
        return {**base, "reasons": [f"live premium still backs the scored {fcall}"]}

    # The live premium no longer backs the frozen side (it went wait / skip / the
    # opposite side). How far has the toward-move premium travelled from baseline?
    # mean_ratio is latest/baseline on the toward side; |ratio-1| is the drift size.
    drift = abs(float(ratio) - 1.0) if ratio is not None else 0.0
    toward_material = drift >= float(cfg["flip_ratio"])
    flip = (lcall == _SIDE_OPPOSITE[fcall]
            and (toward_material or leading)       # magnitude OR a leading signal
            and lconf >= int(cfg["min_premium_conf"]))
    if cfg.get("require_underlying"):
        flip = flip and _tape_allows(lcall, live_premium)

    if flip:
        # Premium / tape materially committed to the OTHER side → it cancels the stale
        # catalyst / pre-market read and the call flips.
        why = "drift" if toward_material else "price/skew reversal"
        return {"call": lcall, "confidence": lconf, "source": "premium_override",
                "reasons": [f"premium flipped to {lcall} ({why}; drift {drift:.0%}, "
                            f"retraced {retraced}, skew {skew}, {utrend}) — cancels the stale {fcall}"]}
    # Premium stopped backing the thesis but hasn't decisively flipped → stand down
    # rather than hold a decaying call or chase a wiggle.
    return {"call": "wait", "confidence": 30, "source": "premium_drift_standdown",
            "reasons": [f"premium no longer backs the scored {fcall} "
                        f"(now {lcall}, drift {drift:.0%}) — stand down, not yet a flip"]}


# ── Path B's decision memory: judge each check against the LAST decision ────────
# `reactive_call` compares the tape with the scored call that locks around 10:00. On its
# own that forgets what the user was last told. `advance` keeps the last CONFIRMED call
# (and the price it was made at) and asks, every check: does it still hold, should we
# stand down, or has it turned into the other side? Persisted on the overnight row
# (verdict.live), so it survives a restart. Thresholds are DB-held (`overnight_drift`;
# `enter_confirm_sec` comes from `overnight_alert.flip_confirm_sec`); they are starting
# points to grade from outcomes, not proven values.
MEMORY_DEFAULTS = {"against_min": 0.01, "against_frac": 0.33,
                   "exit_confirm_sec": 180, "enter_confirm_sec": 540, "max_gap_sec": 900,
                   # consistency grade (docs/simmer_path_b_spec.md §9)
                   "giveback_frac": 0.5, "giveback_min": 0.005, "grade_min_sec": 900}
_STAND_DOWN_CONF = 30


def seconds_since(iso: Any, now: datetime) -> float:
    try:
        return (now - datetime.fromisoformat(str(iso))).total_seconds()
    except (TypeError, ValueError):
        return 0.0


def _age(iso: Any, now: datetime) -> float:
    """Seconds since `iso`; infinity when it is missing or unreadable (the grade and the
    bias rule must not read a bad time as "just now")."""
    try:
        return (now - datetime.fromisoformat(str(iso))).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def _wait(source: str, reason: str) -> dict:
    return {"call": "wait", "confidence": _STAND_DOWN_CONF, "source": source, "reasons": [reason]}


def _options_confirm(call: str, premium: dict, cfg: dict) -> bool:
    """Do price and option demand both back flipping TO `call`? The stock must sit beyond
    its opening baseline on that side, and the side it is moving into must be the one
    being bid (puts over calls for a bear-call, calls over puts for a bull-put)."""
    skew, spot, base = (premium.get(k) for k in ("skew_shift", "spot_now", "spot_baseline"))
    d = str(premium.get("dir") or "").lower()
    if skew is None or not spot or not base or d not in ("up", "down"):
        return False
    puts_over_calls = float(skew) if d == "up" else -float(skew)
    if call == "sell_bear_call":
        return float(spot) < float(base) and puts_over_calls >= float(cfg["skew_flip"])
    return float(spot) > float(base) and -puts_over_calls >= float(cfg["skew_flip"])


def _judge(state: dict, premium: dict, scored: dict, cfg: dict) -> dict:
    """What the tape says NOW, given the last decision. No timing here."""
    last = str(state["call"])
    lcall, lconf = str(premium.get("call") or "wait"), int(premium.get("confidence") or 0)
    out = reactive_call({"call": last, "confidence": state.get("confidence")}, premium,
                        drift_cfg=cfg)
    if out["call"] in _SIDES and last not in _SIDES \
            and _leading_against(out["call"], premium, cfg):
        out = _wait("premium_leading_standdown",
                    f"premium leans {_CALL_WORDS[out['call']]}, but price/skew is turning against it")
    if out["call"] in _SIDES and lcall == out["call"]:
        # A live-backed side carries today's live conviction, or the scored read's own
        # when it is the same side.
        out["confidence"] = (int(scored.get("confidence") or 0)
                             if scored.get("call") == out["call"] else lconf)

    side = state.get("side") or {}
    if (last in _SIDES and side.get("via") == "turned_against" and out["call"] not in _SIDES
            and _options_confirm(last, premium, cfg)):
        # We turned to this side on price + options, against what the gap-based premium
        # verdict can express (it only knows "skip" once a gap is fully reversed). The
        # same evidence has to be what ends it, or the call would drop minutes later.
        out = {"call": last, "confidence": lconf, "source": "turned_against",
               "reasons": [f"price and options still back the {_CALL_WORDS[last]}"]}

    # Price against the last side we called, measured from where we called it.
    spot, ref = premium.get("spot_now"), side.get("spot")
    if not (side.get("call") in _SIDES and spot and ref):
        return out
    move = (float(spot) - float(ref)) / float(ref)
    against = -move if side["call"] == "sell_bull_put" else move
    limit = max(float(cfg["against_min"]), float(cfg["against_frac"]) * abs(float(premium.get("gap") or 0)))
    other, word = _SIDE_OPPOSITE[side["call"]], _CALL_WORDS[side["call"]]
    if out["call"] == other or against < limit / 2:
        return out
    if against >= 2 * limit and _options_confirm(other, premium, cfg):
        return {"call": other, "confidence": lconf, "source": "turned_against",
                "reasons": [f"stock moved {against:.1%} against the {word} and options confirm it"]}
    if out["call"] == side["call"] and (against >= limit or last != side["call"]):
        return _wait("against_last_call", f"stock has moved {against:.1%} against the {word}")
    return out


def advance(state: Optional[dict], premium: dict, scored: Optional[dict], *,
            now: datetime, cfg: dict | None = None) -> dict[str, Any]:
    """One Path B check: the decision (`_decide`, unchanged) plus the bookkeeping the
    consistency grade reads — flips, near-flips, the best price since the call and the
    give-back — and the grade itself. The bookkeeping never changes the call."""
    out = _decide(state, premium, scored, now=now, cfg=cfg)
    return _track(state, out, premium, now, {**DRIFT_DEFAULTS, **MEMORY_DEFAULTS, **(cfg or {})})


def _track(prev: Optional[dict], new: dict, premium: dict, now: datetime, cfg: dict) -> dict:
    prev = prev or {}
    was, call = prev.get("call"), new.get("call")
    out = dict(new)
    flips, wobbles = int(prev.get("flips") or 0), int(prev.get("wobbles") or 0)
    if was in _SIDES and call != was:
        flips += 1                                   # left a sell call (stand-down / reversal)
    elif (was in _SIDES and call == was and (prev.get("pending") or {}).get("call")
          and not out.get("pending")
          and seconds_since(prev.get("read_at"), now) <= float(cfg["max_gap_sec"])):
        wobbles += 1                                 # leaned away, never confirmed
    out["flips"], out["wobbles"] = flips, wobbles
    if was in _SIDES and call != was:                # what a trade on that call closes with
        out["left"] = {"call": was, "grade": prev.get("grade")}

    spot = premium.get("spot_now")
    side = dict(out.get("side") or {})
    gb = None
    if call in _SIDES and side.get("call") == call and side.get("spot") and spot:
        old = prev.get("side") or {}
        same = was == call and old.get("call") == call      # the same call, held since the last check
        if same and old.get("spot"):
            side["spot"] = old["spot"]                       # measured from where it was made
        best = float(old.get("best") or side["spot"]) if same else float(side["spot"])
        best = max(best, float(spot)) if call == "sell_bull_put" else min(best, float(spot))
        side["best"] = best
        out["side"] = side
        ref, sign = float(side["spot"]), (1.0 if call == "sell_bull_put" else -1.0)
        fav, cur = sign * (best - ref) / ref, sign * (float(spot) - ref) / ref
        if fav >= float(cfg["giveback_min"]) and cur <= fav * (1 - float(cfg["giveback_frac"])):
            gb = prev.get("giveback_since") if same and prev.get("giveback_since") else now.isoformat()
    out["giveback_since"] = gb
    out["grade"] = grade(out, now, cfg)
    return out


def grade(st: dict, now: datetime, cfg: dict | None = None) -> Optional[str]:
    """A / B / C / "new" for the running call, None when there is no sell call.
    C: 2+ flips today. new: the call is under 15 min old, or before 10:00. B: one flip,
    a near-flip, or the stock gave back half its move. A: none of that."""
    cfg = {**MEMORY_DEFAULTS, **(cfg or {})}
    if st.get("call") not in _SIDES:
        return None
    if int(st.get("flips") or 0) >= 2:
        return "C"
    if _age(st.get("since"), now) < float(cfg["grade_min_sec"]) or \
            (now.hour, now.minute) < (10, 0):
        return "new"
    if int(st.get("flips") or 0) == 1 or int(st.get("wobbles") or 0) or st.get("giveback_since"):
        return "B"
    return "A"


def held_grade(live: Optional[dict], call: Optional[str]) -> Optional[str]:
    """The last grade `call` had: the running one, or — once the engine has left it, when a
    trade on it closes — the one it had at the last check before leaving."""
    live = live or {}
    if live.get("call") == call:
        return live.get("grade")
    left = live.get("left") or {}
    return left.get("grade") if left.get("call") == call else None


# ── Market bias (per user, docs/simmer_path_b_spec.md §9.2) ─────────
BIAS_FROM = (10, 0)
# bias label → the sell call it is against (mild counts the same as strong); neutral and
# no bias change nothing.
_AGAINST = {"bullish": "sell_bear_call", "mild_bullish": "sell_bear_call",
            "bearish": "sell_bull_put", "mild_bearish": "sell_bull_put"}
BIAS_LABELS = ("bullish", "mild_bullish", "neutral", "mild_bearish", "bearish")


def biased_call(live: dict, bias: Optional[str], now: datetime, holding: Optional[str],
                early_close: bool = False, cfg: dict | None = None) -> tuple[str, float, Optional[str]]:
    """The call one user acts on, given their market bias for today. Pure.
    From 10:00, against any bias but neutral: no NEW entry (held back as wait; it goes in
    later if the bias turns neutral or its way while the call still stands). A call
    already held is kept — except with `early_close` (manual bias only), which drops it
    once the stock gave back half its move and that held for the exit confirm, and keeps
    it out while the give-back lasts. Returns (call, confidence, reason-if-changed)."""
    cfg = {**MEMORY_DEFAULTS, **(cfg or {})}
    call, conf = str(live.get("call") or "wait"), float(live.get("confidence") or 0)
    if bias not in _AGAINST or (now.hour, now.minute) < BIAS_FROM or call != _AGAINST[bias]:
        return call, conf, None
    word = bias.replace("_", " ")
    gb = live.get("giveback_since")
    if early_close and gb and _age(gb, now) >= float(cfg["exit_confirm_sec"]):
        return "wait", _STAND_DOWN_CONF, (f"against today's {word} market bias and the stock "
                                          "gave back half its move")
    if holding != call:
        return "wait", _STAND_DOWN_CONF, f"against today's {word} market bias"
    return call, conf, None


def _decide(state: Optional[dict], premium: dict, scored: Optional[dict], *,
            now: datetime, cfg: dict | None = None) -> dict[str, Any]:
    """One Path B check: last decision + live tape → the decision now. Pure fn.

    Leaving a sell call needs `exit_confirm_sec` of consecutive disagreement; entering
    one needs `enter_confirm_sec`. So a dive steps bull-put → wait quickly, then to
    bear-call only if it holds. A hole in the data longer than `max_gap_sec` restarts the
    clocks: silence is not confirmation.

    The day opens on `wait`: the first sell call has to hold for `enter_confirm_sec` like
    every later one. `confirmed` stays False until that opening wait has stood for
    `exit_confirm_sec` (or a call is entered): one opening read must not cancel an older
    position's alert."""
    cfg = {**DRIFT_DEFAULTS, **MEMORY_DEFAULTS, **(cfg or {})}
    scored = scored if (scored or {}).get("call") else {
        "call": premium.get("call"), "confidence": premium.get("confidence")}
    stamp, spot = now.isoformat(), premium.get("spot_now")
    st = dict(state or {})

    def decide(new: dict, since: str) -> dict:
        changed = bool(st.get("call")) and st["call"] != new["call"]
        out = {**st, **new, "since": since, "at": stamp, "read_at": stamp}
        if changed:
            out["prev"] = {"call": st["call"], "confidence": st.get("confidence"), "at": st.get("at")}
        if new["call"] in _SIDES:
            out["side"] = {"call": new["call"], "spot": spot, "at": stamp, "via": new["source"]}
        return out

    if not st.get("call"):
        first = reactive_call(scored, premium, drift_cfg=cfg)
        if first["call"] in _SIDES and cfg.get("enabled"):
            opening = _wait("opening_read", f"first live read leans {_CALL_WORDS[first['call']]}, "
                                            "waiting for it to hold")
            return {**decide(opening, stamp), "confirmed": False, "off_since": None,
                    "pending": {"call": first["call"], "since": stamp}}
        return {**decide(first, stamp), "confirmed": False}
    if not cfg.get("enabled"):
        new = reactive_call(scored, premium, drift_cfg=cfg)
        since = (st.get("since") if new["call"] == st["call"] else None) or stamp
        return {**decide(new, since), "pending": None, "off_since": None, "confirmed": True}

    now_says = _judge(st, premium, scored, cfg)
    if seconds_since(st.get("read_at"), now) > float(cfg["max_gap_sec"]):
        st.update(pending=None, off_since=None)
        if not st.get("confirmed", True):
            st["since"] = stamp
    if now_says["call"] == st["call"]:
        st.update(now_says, pending=None, off_since=None, read_at=stamp)
        if seconds_since(st.get("since"), now) >= float(cfg["exit_confirm_sec"]):
            st["confirmed"] = True
        if st["call"] in _SIDES and spot and not (st.get("side") or {}).get("spot"):
            st["side"] = {**(st.get("side") or {}), "call": st["call"], "spot": spot, "at": stamp}
        return st

    pending = st.get("pending") or {}
    if pending.get("call") != now_says["call"]:
        pending = {"call": now_says["call"], "since": stamp}
    off_since = st.get("off_since") or stamp
    st.update(pending=pending, off_since=off_since)
    entering = now_says["call"] in _SIDES
    if entering and seconds_since(pending["since"], now) >= float(cfg["enter_confirm_sec"]):
        return {**decide(now_says, pending["since"]), "pending": None, "off_since": None,
                "confirmed": True}
    if st["call"] not in _SIDES:
        if entering:
            return {**st, "read_at": stamp}
        return {**decide(now_says, stamp), "pending": None, "off_since": None}   # wait ↔ skip
    if seconds_since(off_since, now) < float(cfg["exit_confirm_sec"]):
        return {**st, "read_at": stamp}
    if entering:         # off the old call now; the new side keeps confirming
        return {**decide(_wait(now_says["source"], now_says["reasons"][0]), off_since),
                "off_since": None, "confirmed": True}
    return {**decide(now_says, off_since), "pending": None, "off_since": None, "confirmed": True}


# ── Single user-facing verdict: every factor folded in sequence, ONE call out ──
_CALL_WORDS = {"sell_bear_call": "Sell bear-call", "sell_bull_put": "Sell bull-put",
               "wait": "Wait", "skip": "Skip"}


def reconcile(premium: dict, llm: Optional[dict], combiner: Optional[dict], *,
              drift_cfg: dict | None = None) -> dict[str, Any]:
    """Fold EVERY overnight factor into ONE call, and emit the ordered steps that
    produced it — so the card shows a single verdict with its reasoning, never two
    competing opinions. Pure fn; the bake-off candidates in `combiner` are untouched.

    Sequence (each step feeds the next, nothing branches into its own verdict):
      1. Gap + peer context  (the setup)
      2. Premium/price read   (building/holding/fading · extending/holding/retracing)
      3. Catalyst read        (why it moved / deserved / sustain — confirms or trims)
      4. Intraday drift        (premium-is-master override: hold / stand down / flip)
    The step-4 override of the catalyst-gated call IS the final call."""
    premium = premium or {}
    base = (combiner or {}).get("final") or {
        "call": premium.get("call"), "confidence": premium.get("confidence")}
    # Once Path B is running its own decision memory, THAT is the call: the card, the
    # filter and the alert all read the same one.
    live = premium.get("live") or {}
    final = live if live.get("call") else reactive_call(base, premium, drift_cfg=drift_cfg)

    steps: list[dict] = []
    # 1) setup
    dir_ = str(premium.get("dir") or "").lower() or None
    steps.append({"step": "setup", "label": "Overnight gap",
                  "detail": _premium_setup_line(premium)})
    # 2) premium / price read
    pt_, ut_ = premium.get("premium_trend"), premium.get("underlying_trend")
    if pt_ or ut_:
        steps.append({"step": "premium", "label": "Premium & tape",
                      "detail": f"premiums {pt_ or '—'}, underlying {ut_ or '—'} → "
                                f"{_CALL_WORDS.get(str(premium.get('call')), premium.get('call') or '—')}"})
    # 3) catalyst (reasoning only — never its own call)
    if llm and llm.get("call"):
        bits = [b for b in (llm.get("catalyst_type"), llm.get("deserved"),
                            (f"vibe: {llm.get('web_social_sentiment')}" if llm.get("web_social_sentiment") else None),
                            (f"sustain: {llm.get('sustain')}" if llm.get("sustain") else None)) if b]
        steps.append({"step": "catalyst", "label": "Catalyst read",
                      "detail": (llm.get("why_moved") or llm.get("one_liner") or "")
                                + ((" · " + ", ".join(bits)) if bits else "")})
    # 4) intraday drift → the override that decides the final call
    detail = (final.get("reasons") or ["premium backs the call — holding"])[0]
    prev, pending = live.get("prev") or {}, live.get("pending") or {}
    if prev.get("call"):
        detail += f" · was {_CALL_WORDS.get(prev['call'], prev['call'])} until {str(live.get('at'))[11:16]} ET"
    if pending.get("call"):
        detail += f" · now leaning {_CALL_WORDS.get(pending['call'], pending['call'])}, confirming"
    steps.append({"step": "intraday", "label": "Intraday drift",
                  "detail": detail})

    return {"call": final["call"], "confidence": final["confidence"],
            "source": final["source"], "steps": steps}


def _premium_setup_line(premium: dict) -> str:
    gap = premium.get("gap")
    d = str(premium.get("dir") or "").lower()
    move = f"{'down' if d == 'down' else 'up'} {abs(float(gap)) * 100:.1f}%" if gap not in (None, "") else "overnight"
    crowd = premium.get("crowd")
    peer = ("sector-wide (more durable)" if crowd in ("sector_wide", "with_market")
            else "lone move (revert-prone)" if crowd in ("lone", "against_market")
            else "mixed peer signal")
    return f"gapped {move} · {peer}"
