"""Level Engine config — `facades_levels_engine.config` (KEY=VALUE, `#` comments).

Spec: docs/matrix_spec.md (Level Engine) §4. Every key has the spec default; the loader
validates the inter-key constraints the state machine relies on (§4, §7):
  TEST_PTS > BUFFER_PTS, KNIFE_PTS >= 2*BUFFER_PTS, CLUSTER_PTS >= 2*BUFFER_PTS.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, fields, replace
from datetime import date, time
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent / "facades_levels_engine.config"
ENV_VAR = "LEVEL_ENGINE_CONFIG"


class ConfigError(ValueError):
    pass


def _hhmm(v: str) -> time:
    h, _, m = v.strip().partition(":")
    return time(int(h), int(m))


@dataclass(frozen=True)
class LevelConfig:
    backend_feed_url: str = "http://edgelane-backend:8789/internal/feed"
    internal_feed_token: str = ""
    symbol: str = "SPX"
    tick_sec: int = 20
    session: str = "09:30-16:00"
    ratio_lock_time: str = "09:35"
    buffer_pts: float = 2.5
    test_pts: float = 6.0
    hold_min: float = 10.0
    grace_sec: float = 60.0
    knife_pts: float = 5.0
    cluster_pts: float = 5.0
    contest_crosses: int = 3
    contest_window_min: float = 30.0
    detail_window_min: float = 30.0
    evidence_half_life_min: float = 15.0
    evidence_scale: float = 1.0
    lean_logodds: float = 1.25        # §8.5: added ONCE per (lean, level, event), then decays
    thin_floor: float = 0.15
    evidence_dedup_eps: float = 0.05  # §8.5 de-dup: a persistent evidence (same agent / kind /
                                      # scenario / detail key) adds to ℓ once; re-posts add
                                      # only a weight change larger than this
    decide_margin: float = 0.20
    flip_margin: float = 0.30
    min_dwell_min: float = 5.0
    max_repass: int = 2
    reach: str = "both"
    hit_tol_pts: float = 5.0          # §12: directional win = spot within this of the target;
                                      # range loss = spot this far outside its bounds
    min_pick_shown_min: float = 15.0  # §12: a pick's win / loss counts only if it was the shown
                                      # pick this long (cumulative, until decided / the close)
                                      # — or was decided (target hit / zone exit) while shown
    pick_switch_margin: float = 5.0   # §8.4: composite pts a challenger needs to replace the pick
    health_hysteresis: float = 0.05   # §8.4: R/R must clear a health band edge by this to change band
    # per-strike premium tracker (brain/premium.py)
    premium_pull_min: float = 0.25    # |score| at/above this = pull / fade (else neutral)
    premium_iv_scale_pts: float = 2.0  # IV drift (vol pts) that ≈ full IV signal (tanh scale)
    premium_excess_scale: float = 0.5  # excess $ as a multiple of mid ≈ full signal
    premium_skew_scale_pts: float = 2.0  # put-skew drift (vol pts) ≈ full skew signal
    # retention (retention.py): lvl_ticks kept this many trading days (replay / scorecard)
    replay_keep_days: int = 10
    bias_hysteresis: float = 5.0      # combined bias (brain/bias.py): score pts past a band edge
                                      # before the chip's label changes
    # graded-pick stats (read_api /levels/stats → Matrix win rate, regime, posts, email)
    # count only entries from this ET trade date on (YYYY-MM-DD; blank = all). Lets a
    # rules change start a clean record without deleting the history.
    stats_since: str = ""
    stats_daily: bool = True          # the graded record restarts every trading day (ET)
    # manager call logic (not grading): a thesis breaks this far past its invalidation
    # level (2026-12-03 loss audit; was BUFFER_PTS = 2.5 — noise)
    invalidation_pts: float = 5.0
    tight_box_pts: float = 20.0       # target-to-invalidation narrower than this = chop:
                                      # range (or wait), never a direction; 0 = off
    # outside the level map (above / below every level): target the way BACK to the
    # last level (true), or stop for the day as the v1 spec did (false → 'done')
    outside_map_back: bool = True
    # manager (brain/manager.py)
    no_trade_on_skip: bool = True     # a best structure scored "do not trade" → no pick (the
                                      # call and the grid still show; nothing is graded)
    guess_margin: float = 0.05        # a standing best guess holds unless another beats it by this
    always_call: bool = True          # 2026-12-08 owner: always show the best call toward the
                                      # next level (up / down / range); wait only with no levels
    thesis_lock: bool = True          # a directional / range call changes only when its
                                      # (ratcheting) invalidation breaks by BUFFER_PTS
    open_wait: bool = False           # v1 open wait (no first call until a level settles) —
                                      # OFF since 2026-12-08: the engine decides from the levels
                                      # available at any moment
    lvl_db_url: str = ""
    lvl_replay_db_url: str = ""
    read_port: int = 8791
    admin_port: int = 8790
    strike_step: float = 5.0          # SPX listed-strike grid (§6)
    typo_check_pct: float = 30.0      # §17: admin asks to confirm a level > ±this % from the last trade; 0 = off

    # ---- derived ----
    @property
    def session_open(self) -> time:
        return _hhmm(self.session.split("-")[0])

    @property
    def session_close(self) -> time:
        return _hhmm(self.session.split("-")[1])

    @property
    def ratio_lock(self) -> time:
        return _hhmm(self.ratio_lock_time)

    def validate(self) -> "LevelConfig":
        if not self.test_pts > self.buffer_pts:
            raise ConfigError("TEST_PTS must be > BUFFER_PTS")
        if not self.knife_pts >= 2 * self.buffer_pts:
            raise ConfigError("KNIFE_PTS must be >= 2*BUFFER_PTS")
        if not self.cluster_pts >= 2 * self.buffer_pts:
            raise ConfigError("CLUSTER_PTS must be >= 2*BUFFER_PTS")
        if self.reach not in ("both", "near", "extreme"):
            raise ConfigError("REACH must be both|near|extreme")
        if self.hit_tol_pts < 0:
            raise ConfigError("HIT_TOL_PTS must be >= 0")
        if not (0 < self.premium_pull_min < 1) or min(self.premium_iv_scale_pts,
                                                      self.premium_excess_scale,
                                                      self.premium_skew_scale_pts) <= 0:
            raise ConfigError("PREMIUM_PULL_MIN must be in (0, 1) and the PREMIUM_*_SCALE* > 0")
        if self.evidence_dedup_eps < 0:
            raise ConfigError("EVIDENCE_DEDUP_EPS must be >= 0")
        if self.tight_box_pts < 0:
            raise ConfigError("TIGHT_BOX_PTS must be >= 0")
        if self.invalidation_pts < self.buffer_pts:
            raise ConfigError("INVALIDATION_PTS must be >= BUFFER_PTS")
        if self.min_pick_shown_min < 0:
            raise ConfigError("MIN_PICK_SHOWN_MIN must be >= 0")
        if self.stats_since:
            try:
                date.fromisoformat(self.stats_since)
            except ValueError:
                raise ConfigError("STATS_SINCE must be YYYY-MM-DD (or blank)")
        if self.replay_keep_days < 1:
            raise ConfigError("REPLAY_KEEP_DAYS must be >= 1")
        if self.health_hysteresis < 0:
            raise ConfigError("HEALTH_HYSTERESIS must be >= 0")
        if self.pick_switch_margin < 0:
            raise ConfigError("PICK_SWITCH_MARGIN must be >= 0")
        if not (self.typo_check_pct >= 0 and self.typo_check_pct != float("inf")):
            raise ConfigError("TYPO_CHECK_PCT must be >= 0 (0 disables the check)")
        if self.tick_sec <= 0 or self.hold_min <= 0:
            raise ConfigError("TICK_SEC and HOLD_MIN must be > 0")
        self.session_open, self.session_close, self.ratio_lock  # parse check
        return self

    def with_overrides(self, **kw) -> "LevelConfig":
        return replace(self, **kw).validate()


def parse_kv(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip().upper()] = v.split(" #")[0].strip().strip('"').strip("'")
    return out


def from_mapping(raw: dict[str, str], base: LevelConfig | None = None) -> LevelConfig:
    base = base or LevelConfig()
    kw = {}
    for f in fields(LevelConfig):
        key = f.name.upper()
        if key not in raw:
            continue
        v = raw[key]
        typ = type(getattr(base, f.name))
        try:
            if typ is bool:             # bool("false") is True — parse the word
                lv = v.strip().lower()
                if lv not in ("true", "false", "1", "0", "yes", "no", "on", "off"):
                    raise ValueError(f"not a boolean: {v!r}")
                kw[f.name] = lv in ("true", "1", "yes", "on")
                continue
            kw[f.name] = typ(v) if typ is not str else v
        except ValueError as e:
            raise ConfigError(f"{key}: {e}") from e
    return replace(base, **kw).validate()


def load_config(path: str | Path | None = None) -> LevelConfig:
    """Load the config file (path arg → $LEVEL_ENGINE_CONFIG → package default).
    A missing file yields the defaults (tests / replay with no secrets)."""
    p = Path(path or os.environ.get(ENV_VAR) or DEFAULT_PATH)
    raw = parse_kv(p.read_text()) if p.is_file() else {}
    return from_mapping(raw)
