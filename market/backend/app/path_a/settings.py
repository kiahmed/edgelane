"""Path A v2 settings (spec §12.3) — typed, code defaults, DB overrides.

Read-only from Supabase: the `path_a` row of `public.simmer_engine_settings`
(section → settings jsonb, the same table Simmer's `simmer_config` reads). The
loader is a small copy of that pattern (C1: Path A owns its loader; nothing in
`simmer_config` is imported). Path A never writes this table.

Safety defaults (P1 brief): `enabled=False` (kill switch off), `shadow=True`
(decisions logged and graded, never acted on), `paper_enabled=False`.

**Fail closed** (reviewer rule 5): a failed read, a None read, a section that
is not a JSON object, or a switch (`enabled` / `shadow` / `paper_enabled`) that
is not a bool gives enabled=False, shadow=True, paper_enabled=False —
`FAIL_CLOSED`, independent of whatever the code defaults say.

Validation: every other known key is type-checked and clamped to a safe range;
a wrong type falls back to the default; unknown keys are ignored. Each problem
becomes a warning string (also logged) so `/status` can show it.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, fields, replace
from datetime import time
from typing import Any, Awaitable, Callable, Mapping, Optional

from app.path_a.contracts import EventType, ExitPlan
from app.path_a.decide import DEFAULT_SETTINGS as DECIDE_DEFAULTS
from app.path_a.detector import DetectorParams
from app.path_a.playbook import Playbook, RISK_DEFAULTS
from app.path_a.prompts import DEFAULT_EXPLAIN

log = logging.getLogger("edgelane.path_a.settings")

SECTION = "path_a"
TABLE = "simmer_engine_settings"
BACKENDS = ("gemini", "openai", "fake")
_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


@dataclass(frozen=True)
class PathASettings:
    # --- switches (P1 brief: shadow by default, kill switch off)
    enabled: bool = False                 # kill switch: False = the loop does nothing
    shadow: bool = True                   # log + grade only
    paper_enabled: bool = False           # Path A paper fills (simulated; labelled shadow while shadow=True)
    tickers: tuple[str, ...] = ()
    # --- schedule (§4)
    cycle_min: int = 5                    # 5–10 (D2); housekeeping cadence (P2: the cycle)
    premarket_start: time = time(4, 0)
    regular_open_fallback: time = time(9, 30)   # used when the calendar can't be read
    regular_close_fallback: time = time(16, 0)
    flatten_before_close_min: int = 5     # paper out at close − 5 (15:55; 12:55 on a half day)
    grading_window_min: int = 30          # 16:00–16:30 (from the real close)
    tradier_quiet_start: time = time(7, 0)    # C4: stay light on Tradier 07:00–09:30
    tradier_quiet_end: time = time(9, 30)
    # --- load (§5, C4)
    max_concurrent_tickers: int = 6
    max_concurrent_llm: int = 3
    debounce_s: int = 60                  # per-ticker re-evaluation debounce (§4, §9)
    queue_max: int = 256
    # --- cost (§11, D5)
    daily_cost_cap_usd: float = 10.0
    cost_low_frac: float = 0.70
    cost_normal_frac: float = 0.90
    cost_breaking_frac: float = 1.00
    # --- research (§7.1, D1)
    research_backend: str = "gemini"
    prompt_version: str = DEFAULT_EXPLAIN
    explain_lookback_min: int = 60        # "what happened in the last 60 minutes?" (§5A 2)
    explain_timeout_s: float = 30.0
    # --- auto-off (§5C kill switch row)
    auto_off_losses: int = 3              # N consecutive losing paper trades → off
    feed_stale_s: int = 120               # no stream message this long in a session → fault
    # --- paper (§8.3)
    paper_tick_s: float = 15.0
    entry_retry_s: int = 120              # keep retrying a paper entry this long (spreads blow out)
    # --- grading (§10)
    grade_horizons_min: tuple[int, ...] = (15, 30, 60)
    # --- tuned rule sets (pass-through after key/type checks)
    detector: DetectorParams = field(default_factory=DetectorParams)
    decide: Mapping[str, Any] = field(default_factory=dict)       # overrides of decide.DEFAULT_SETTINGS
    risk: Mapping[str, Any] = field(default_factory=dict)         # overrides of playbook.RISK_DEFAULTS
    exit_plan: ExitPlan = field(default_factory=ExitPlan)
    playbooks: Mapping[EventType, Mapping[str, Any]] = field(default_factory=dict)
    plays: Mapping[str, Any] = field(default_factory=dict)        # paper's pick_play settings

    @property
    def acting(self) -> bool:
        """True only when a `go` may open a Path A **paper** trade (simulated
        fills; P1 never trades for real). The trade carries `shadow` as a label:
        in shadow mode it is graded but marked as not acted on (P1 brief)."""
        return self.enabled and self.paper_enabled

    @property
    def paper_mode(self) -> str:
        """Plain words for /status: shadow alone never means "nothing opens"."""
        if not self.paper_enabled:
            return "paper OFF (decisions logged only)"
        return "paper ON (shadow-labelled)" if self.shadow else "paper ON"

    def decide_settings(self) -> dict:
        return {**DECIDE_DEFAULTS, **dict(self.decide)}

    def risk_limits(self) -> dict:
        return {**RISK_DEFAULTS, **dict(self.risk)}

    def public(self) -> dict:
        """JSON-safe view for /status (no secrets live here)."""
        return {
            "enabled": self.enabled, "shadow": self.shadow, "paper_enabled": self.paper_enabled,
            "acting": self.acting, "paper_mode": self.paper_mode,
            "tickers": list(self.tickers), "cycle_min": self.cycle_min,
            "premarket_start": self.premarket_start.strftime("%H:%M"),
            "max_concurrent_tickers": self.max_concurrent_tickers,
            "max_concurrent_llm": self.max_concurrent_llm, "debounce_s": self.debounce_s,
            "daily_cost_cap_usd": self.daily_cost_cap_usd,
            "cost_fracs": [self.cost_low_frac, self.cost_normal_frac, self.cost_breaking_frac],
            "research_backend": self.research_backend, "prompt_version": self.prompt_version,
            "auto_off_losses": self.auto_off_losses, "feed_stale_s": self.feed_stale_s,
        }


DEFAULTS = PathASettings()
_CLOSED_SWITCHES = {"enabled": False, "shadow": True, "paper_enabled": False}
#: Rule 5: what any failed / None / invalid read yields — fixed, not "the defaults".
FAIL_CLOSED = replace(DEFAULTS, **_CLOSED_SWITCHES)

# key → (min, max) for numbers
_RANGES: dict[str, tuple[float, float]] = {
    "cycle_min": (5, 10),
    "flatten_before_close_min": (1, 30),
    "grading_window_min": (5, 120),
    "max_concurrent_tickers": (1, 32),
    "max_concurrent_llm": (1, 10),
    "debounce_s": (0, 3600),
    "queue_max": (16, 10_000),
    "daily_cost_cap_usd": (0.0, 100.0),
    "cost_low_frac": (0.0, 1.0),
    "cost_normal_frac": (0.0, 1.0),
    "cost_breaking_frac": (0.0, 1.0),
    "explain_lookback_min": (5, 24 * 60),
    "explain_timeout_s": (5.0, 120.0),
    "auto_off_losses": (1, 50),
    "feed_stale_s": (10, 3600),
    "paper_tick_s": (1.0, 300.0),
    "entry_retry_s": (0, 1800),
}
_BOOLS = tuple(_CLOSED_SWITCHES)
_TIMES: dict[str, tuple[time, time]] = {
    "premarket_start": (time(4, 0), time(9, 30)),
    "regular_open_fallback": (time(9, 30), time(9, 30)),
    "regular_close_fallback": (time(13, 0), time(16, 0)),
    "tradier_quiet_start": (time(0, 0), time(23, 59)),
    "tradier_quiet_end": (time(0, 0), time(23, 59)),
}
# also accepted under the brief's names
_ALIASES = {"concurrency_tickers": "max_concurrent_tickers",
            "concurrency_llm": "max_concurrent_llm"}


def _parse_hhmm(v: Any) -> Optional[time]:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", v) if isinstance(v, str) else None
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    return time(h, mi) if 0 <= h <= 23 and 0 <= mi <= 59 else None


def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x \
        and x not in (float("inf"), float("-inf"))


def _num(key: str, v: Any, default: Any, warn: list[str]) -> Any:
    if not _is_num(v):
        warn.append(f"{key}: not a number ({v!r}) — default {default}")
        return default
    lo, hi = _RANGES[key]
    out = min(max(v, lo), hi)
    if out != v:
        warn.append(f"{key}: {v} clamped to {out}")
    return int(round(out)) if isinstance(default, int) else float(out)


def _detector(v: Any, warn: list[str]) -> DetectorParams:
    base = DetectorParams()
    if not isinstance(v, dict):
        warn.append("detector: not an object — defaults")
        return base
    known = {f.name for f in fields(DetectorParams)}
    over: dict[str, Any] = {}
    for k, x in v.items():
        if k not in known:
            warn.append(f"detector.{k}: unknown key ignored")
            continue
        d = getattr(base, k)
        if k == "min_shares_by_ticker":
            if isinstance(x, dict) and all(isinstance(n, int) and not isinstance(n, bool)
                                           and n >= 0 for n in x.values()):
                over[k] = {str(t).upper(): int(n) for t, n in x.items()}
            else:
                warn.append("detector.min_shares_by_ticker: bad map ignored")
        elif k == "day_move_max_age_min" and x is None:
            over[k] = None
        elif isinstance(d, bool):
            if isinstance(x, bool):
                over[k] = x
            else:
                warn.append(f"detector.{k}: not a bool ignored")
        elif _is_num(x) and x >= 0:
            over[k] = float(x) if isinstance(d, float) else int(x)
        else:
            warn.append(f"detector.{k}: bad value {x!r} ignored")
    return replace(base, **over)


def _overrides(name: str, v: Any, defaults: Mapping[str, Any], warn: list[str]) -> dict:
    """Known keys only, same scalar kind as the default (bool/number/str/sequence)."""
    if not isinstance(v, dict):
        warn.append(f"{name}: not an object — defaults")
        return {}
    out: dict[str, Any] = {}
    for k, x in v.items():
        if k not in defaults:
            warn.append(f"{name}.{k}: unknown key ignored")
            continue
        d = defaults[k]
        if isinstance(d, bool):
            ok = isinstance(x, bool)
        elif isinstance(d, (int, float)):
            ok = _is_num(x)
        elif isinstance(d, str):
            ok = isinstance(x, str)
        elif isinstance(d, (list, tuple, dict)):
            ok = isinstance(x, (list, tuple, dict))
        else:
            ok = False
        if ok:
            out[k] = tuple(x) if isinstance(d, tuple) else x
        else:
            warn.append(f"{name}.{k}: bad value {x!r} ignored")
    return out


def _exit_plan(v: Any, warn: list[str]) -> ExitPlan:
    base = ExitPlan()
    if not isinstance(v, dict):
        warn.append("exit_plan: not an object — defaults")
        return base
    over: dict[str, Any] = {}
    for k, x in v.items():
        if k == "tp_ladder":
            try:
                rungs = [(float(g), float(f)) for g, f in x]
                if not (rungs and all(g > 0 and 0 < f <= 1 for g, f in rungs)
                        and sum(f for _, f in rungs) <= 1.0 + 1e-9):
                    raise ValueError
                over[k] = sorted(rungs)
            except (TypeError, ValueError):
                warn.append("exit_plan.tp_ladder: bad ladder ignored")
        elif k == "runner_trail_pct":
            if _is_num(x) and 0 < x < 1:
                over[k] = float(x)
            else:
                warn.append(f"exit_plan.runner_trail_pct: {x!r} ignored")
        elif k == "stop_pct":
            if _is_num(x) and -1 < x < 0:
                over[k] = float(x)
            else:
                warn.append(f"exit_plan.stop_pct: {x!r} ignored (must be between −1 and 0)")
        elif k == "max_hold_min":
            if isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= 390:
                over[k] = x
            else:
                warn.append(f"exit_plan.max_hold_min: {x!r} ignored")
        else:
            warn.append(f"exit_plan.{k}: unknown key ignored")
    return replace(base, **over)


def _playbooks(v: Any, warn: list[str]) -> dict[EventType, dict]:
    if not isinstance(v, dict):
        warn.append("playbooks: not an object — defaults")
        return {}
    pb_fields = {f.name for f in fields(Playbook)} - {"event_type"}
    out: dict[EventType, dict] = {}
    for et_name, over in v.items():
        try:
            et = EventType(str(et_name))
        except ValueError:
            warn.append(f"playbooks.{et_name}: unknown event type ignored")
            continue
        if not isinstance(over, dict):
            warn.append(f"playbooks.{et_name}: not an object ignored")
            continue
        good: dict[str, Any] = {}
        for k, x in over.items():
            if k not in pb_fields:
                warn.append(f"playbooks.{et_name}.{k}: unknown key ignored")
            elif k in ("enabled", "allow_premarket"):
                if isinstance(x, bool):
                    good[k] = x
                else:
                    warn.append(f"playbooks.{et_name}.{k}: not a bool ignored")
            elif _is_num(x) and x >= 0:
                good[k] = int(x) if k in ("min_conviction", "max_hold_min") else float(x)
            else:
                warn.append(f"playbooks.{et_name}.{k}: bad value ignored")
        if good:
            out[et] = good
    return out


def _horizons(v: Any, warn: list[str]) -> Optional[tuple[int, ...]]:
    if (isinstance(v, list) and v and all(isinstance(x, int) and not isinstance(x, bool)
                                          and 1 <= x <= 390 for x in v)):
        return tuple(sorted(set(v)))
    warn.append("grade_horizons_min: bad list — default")
    return None


def parse_settings(raw: Any) -> tuple[PathASettings, list[str]]:
    """The `path_a` section's jsonb → (settings, warnings). Never raises.

    An unreadable section (bad JSON, not an object, None) → FAIL_CLOSED. A switch
    that isn't a bool → all three switches closed (rule 5)."""
    warn: list[str] = []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return FAIL_CLOSED, ["path_a: settings are not valid JSON — fail closed"]
    if not isinstance(raw, dict):
        return FAIL_CLOSED, ["path_a: settings are not an object — fail closed"]
    vals: dict[str, Any] = {}
    bad_switch = False
    for key, v in raw.items():
        key = _ALIASES.get(key, key)
        if key in _BOOLS:
            if isinstance(v, bool):
                vals[key] = v
            else:
                bad_switch = True
                warn.append(f"{key}: not a bool ({v!r}) — every switch fails closed")
        elif key in _RANGES:
            vals[key] = _num(key, v, getattr(DEFAULTS, key), warn)
        elif key in _TIMES:
            t = _parse_hhmm(v)
            lo, hi = _TIMES[key]
            if t is None:
                warn.append(f"{key}: not HH:MM ({v!r}) — default")
            else:
                c = min(max(t, lo), hi)
                if c != t:
                    warn.append(f"{key}: {v} clamped to {c.strftime('%H:%M')}")
                vals[key] = c
        elif key == "tickers":
            if isinstance(v, list):
                ts, bad = [], []
                for t in v:
                    u = t.strip().upper() if isinstance(t, str) else ""
                    (ts if _TICKER.match(u) else bad).append(u or repr(t))
                if bad:
                    warn.append(f"tickers: ignored {bad}")
                vals[key] = tuple(dict.fromkeys(ts))[:50]
            else:
                warn.append("tickers: not a list — none")
        elif key == "research_backend":
            if v in BACKENDS:
                vals[key] = v
            else:
                warn.append(f"research_backend: {v!r} not one of {BACKENDS} — gemini")
        elif key == "prompt_version":
            if isinstance(v, str) and v.strip():
                vals[key] = v.strip()
            else:
                warn.append("prompt_version: bad value — default")
        elif key == "grade_horizons_min":
            h = _horizons(v, warn)
            if h:
                vals[key] = h
        elif key == "detector":
            vals[key] = _detector(v, warn)
        elif key == "decide":
            vals[key] = _overrides("decide", v, DECIDE_DEFAULTS, warn)
        elif key == "risk":
            vals[key] = _overrides("risk", v, RISK_DEFAULTS, warn)
        elif key == "exit_plan":
            vals[key] = _exit_plan(v, warn)
        elif key == "playbooks":
            vals[key] = _playbooks(v, warn)
        elif key == "plays":
            if isinstance(v, dict):
                vals[key] = dict(v)
            else:
                warn.append("plays: not an object — defaults")
        else:
            warn.append(f"{key}: unknown key ignored")
    s = replace(DEFAULTS, **vals)
    if bad_switch:
        s = replace(s, **_CLOSED_SWITCHES)
    # cost thresholds must be ordered: probes ≤ normal ≤ breaking (§11)
    if not s.cost_low_frac <= s.cost_normal_frac <= s.cost_breaking_frac:
        warn.append(f"cost fracs {s.cost_low_frac}/{s.cost_normal_frac}/"
                    f"{s.cost_breaking_frac} not ordered — defaults")
        s = replace(s, cost_low_frac=DEFAULTS.cost_low_frac,
                    cost_normal_frac=DEFAULTS.cost_normal_frac,
                    cost_breaking_frac=DEFAULTS.cost_breaking_frac)
    if s.tradier_quiet_end < s.tradier_quiet_start:
        warn.append("tradier quiet window inverted — defaults")
        s = replace(s, tradier_quiet_start=DEFAULTS.tradier_quiet_start,
                    tradier_quiet_end=DEFAULTS.tradier_quiet_end)
    for w in warn:
        log.warning("path_a settings: %s", w)
    return s, warn


# ------------------------------------------------------------------ loader ----

FetchRows = Callable[[], Awaitable[Optional[list]]]


async def _default_fetch() -> Optional[list]:
    """Read-only: the `path_a` row of simmer_engine_settings (service role)."""
    from app import supabase_admin   # lazy: importing this module opens nothing
    return await supabase_admin.select_many(TABLE, filters={"section": f"eq.{SECTION}"})


@dataclass
class LoadResult:
    settings: PathASettings
    warnings: list[str]
    source: str                           # "db" | "no_row" | "error"

    @property
    def ok(self) -> bool:
        return self.source != "error"


async def load_settings(fetch: Optional[FetchRows] = None) -> LoadResult:
    """Read `simmer_engine_settings.path_a` and validate it. Never raises.

    No row → code defaults (which are closed). A failed read (None / exception)
    → FAIL_CLOSED (rule 5): the loop stops acting until a good read.
    """
    try:
        rows = await (fetch or _default_fetch)()
    except Exception as e:                                   # noqa: BLE001
        log.warning("path_a settings read failed: %s", type(e).__name__)
        return LoadResult(FAIL_CLOSED, [f"read failed: {type(e).__name__} — fail closed"],
                          "error")
    if rows is None or not isinstance(rows, list):
        return LoadResult(FAIL_CLOSED, ["read failed (Supabase unavailable) — fail closed"],
                          "error")
    row = next((r for r in rows if isinstance(r, dict)
                and str(r.get("section") or "").strip() == SECTION), None)
    if row is None:
        return LoadResult(FAIL_CLOSED, [], "no_row")
    s, warn = parse_settings(row.get("settings"))
    return LoadResult(s, warn, "db")
