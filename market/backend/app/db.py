"""DuckDB schema + connection management for EdgeLane MARKET.

Tables:
    bias_decisions     one row per derived bias (poller-submitted)
    outcomes           evaluator-populated win/loss per decision
    outcome_daily_summary  one row per (session_date, symbol): end-of-day rollup
                       + data-quality flag (see evaluator.archive_completed_days)
"""
from __future__ import annotations
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
import logging

import duckdb

_log = logging.getLogger("edgelane.market.db")


def _utc_iso(v):
    """Render a stored (naive-UTC) datetime as an explicit UTC ISO string (…Z).

    DuckDB hands back naive datetimes; serialized bare they read as local time in
    the browser. Stamping UTC keeps the instant unambiguous. Passes through None
    and already-formatted strings untouched.
    """
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return v


_SCHEMA = """
-- Retired 2026-12 (docs/open_items.md › Data / housekeeping): gex_snapshots was
-- written every poll and never read; the provider-extension tables and
-- news_signal_seen were empty with no live writer. Idempotent drops on boot.
DROP TABLE IF EXISTS gex_snapshots;
DROP SEQUENCE IF EXISTS seq_gex_snapshots;
DROP TABLE IF EXISTS gex_profile_snapshots;
DROP SEQUENCE IF EXISTS seq_gex_profile_snapshots;
DROP TABLE IF EXISTS edgelane_provider_display;
DROP SEQUENCE IF EXISTS seq_edgelane_provider_display;
DROP TABLE IF EXISTS news_signal_seen;
-- moved to Postgres (supabase migration 0038): one send per session across replicas
DROP TABLE IF EXISTS matrix_daily_email_log;

CREATE SEQUENCE IF NOT EXISTS seq_bias_decisions;
CREATE TABLE IF NOT EXISTS bias_decisions (
    id                    BIGINT     PRIMARY KEY DEFAULT nextval('seq_bias_decisions'),
    ts                    TIMESTAMP  NOT NULL,
    symbol                VARCHAR    NOT NULL,
    expiration            DATE       NOT NULL,
    spot_at_decision      DOUBLE     NOT NULL,
    score                 DOUBLE,
    label                 VARCHAR,
    confidence            VARCHAR,
    put_wall_strike       DOUBLE,
    put_wall_strength     VARCHAR,
    put_wall_net_gex      DOUBLE,
    call_wall_strike      DOUBLE,
    call_wall_strength    VARCHAR,
    call_wall_net_gex     DOUBLE,
    recommended_strategies VARCHAR,
    -- Engine-pick capture for spread-outcome eval (see docs/matrix_spec.md (Part II, spread-outcome eval)).
    -- NULL when the poll produced no pick → the row is never graded.
    pick_legs             VARCHAR,    -- JSON: the pick's legs (strike/side/long_short/symbol)
    pick_entry_mid        DOUBLE,     -- the pick's mid net premium at decision
    pick_spread_type      VARCHAR,    -- 'credit' | 'debit'
    pick_strategy         VARCHAR     -- strategy key (bull_put, bear_call, …)
);
CREATE INDEX IF NOT EXISTS idx_bias_lookup
    ON bias_decisions (symbol, ts);

CREATE TABLE IF NOT EXISTS outcomes (
    decision_id        BIGINT       PRIMARY KEY,
    evaluated_at       TIMESTAMP    NOT NULL,
    spot_at_eval       DOUBLE       NOT NULL,
    elapsed_minutes    DOUBLE       NOT NULL,
    predicted_direction VARCHAR,
    actual_move_pct    DOUBLE,
    result             VARCHAR,
    -- Spread-outcome eval columns (additive; legacy spot fields above are kept
    -- as context). favorable_delta = premium move in the pick's profit direction.
    entry_net_premium  DOUBLE,
    eval_net_premium   DOUBLE,
    favorable_delta    DOUBLE,
    friction_band      DOUBLE,
    spread_type        VARCHAR
);

-- End-of-day rollup + data-quality flag, one row per (session_date, symbol).
-- Written by the evaluator after the ET day rolls over (archive_completed_days).
-- Raw bias_decisions/outcomes are kept forever; this is the modeling-friendly,
-- deduped daily record. `complete` = session was fully/mostly covered with no big
-- polling gaps (partial days are kept but flagged so modeling can filter them out).

CREATE TABLE IF NOT EXISTS outcome_daily_summary (
    session_date  DATE       NOT NULL,
    symbol        VARCHAR    NOT NULL,
    n             INTEGER    NOT NULL,
    wins          INTEGER    NOT NULL,
    losses        INTEGER    NOT NULL,
    neutrals      INTEGER    NOT NULL,
    accuracy_pct  DOUBLE,
    first_ts      TIMESTAMP,
    last_ts       TIMESTAMP,
    span_min      DOUBLE,
    max_gap_min   DOUBLE,
    coverage_pct  DOUBLE,
    complete      BOOLEAN    NOT NULL,
    created_at    TIMESTAMP  NOT NULL,
    PRIMARY KEY (session_date, symbol)
);

-- Additive migrations for DuckDB files created before the spread-outcome eval.
ALTER TABLE bias_decisions ADD COLUMN IF NOT EXISTS pick_legs VARCHAR;
ALTER TABLE bias_decisions ADD COLUMN IF NOT EXISTS pick_entry_mid DOUBLE;
ALTER TABLE bias_decisions ADD COLUMN IF NOT EXISTS pick_spread_type VARCHAR;
ALTER TABLE bias_decisions ADD COLUMN IF NOT EXISTS pick_strategy VARCHAR;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS entry_net_premium DOUBLE;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS eval_net_premium DOUBLE;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS favorable_delta DOUBLE;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS friction_band DOUBLE;
ALTER TABLE outcomes ADD COLUMN IF NOT EXISTS spread_type VARCHAR;



-- Per-ticker debit-spread strike-selection config (see strike_profiles.py).
-- NULL width bounds / offset mean "derive from the expected move".
CREATE TABLE IF NOT EXISTS strike_profiles (
    symbol          VARCHAR PRIMARY KEY,
    enabled         BOOLEAN,
    long_delta_lo   DOUBLE,
    long_delta_hi   DOUBLE,
    long_offset_pts DOUBLE,
    short_min_delta DOUBLE,
    min_width_pts   DOUBLE,
    max_width_pts   DOUBLE,
    target_source   VARCHAR,
    round_snap      DOUBLE,
    min_oi          INTEGER,
    min_vol         INTEGER,
    updated_at      TIMESTAMP
);

-- ---------------------------------------------------------------------------
-- Simmer — premium-selling readiness engine (see docs/simmer_path_a_spec.md).
-- NOTE: none of these tables carries a user identifier. They are market data,
-- computed once per (symbol[, expiration]) and shared across every user
-- watching that ticker; all user-scoped state (watchlists, alerts, settings)
-- lives in Supabase under RLS. Per-user thresholds are applied at READ time.
-- ---------------------------------------------------------------------------

-- Daily IV/RV history. This is the series IV Rank and IV Percentile are computed
-- from, so it only accrues forward -- start recording before anything reads it.
-- atm_iv_xern is EX-EARNINGS: including the earnings hump would let one
-- quarterly spike pin the 52-week max for a year.
CREATE TABLE IF NOT EXISTS simmer_iv_history (
    session_date  DATE    NOT NULL,
    symbol        VARCHAR NOT NULL,
    atm_iv        DOUBLE,          -- 30d constant-maturity, variance-interpolated
    atm_iv_xern   DOUBLE,          -- same, earnings effect removed
    iv60          DOUBLE,
    iv90          DOUBLE,
    rv20_yz       DOUBLE,          -- Yang-Zhang realized vol, 20d
    rv20_cc       DOUBLE,          -- zero-mean close-to-close, 20d (cross-check)
    open_px       DOUBLE,
    high_px       DOUBLE,
    low_px        DOUBLE,
    close_px      DOUBLE,
    skew_25d      DOUBLE,          -- IV(25d put) - IV(25d call), equity convention
    PRIMARY KEY (session_date, symbol)
);
CREATE INDEX IF NOT EXISTS idx_simmer_iv_history_symbol
    ON simmer_iv_history (symbol, session_date);

-- Tier-1 research cache: keyed on SYMBOL ONLY, so a second expiration on the
-- same ticker reuses the whole block. Per-field TTLs are enforced in code via
-- the *_at columns; a catalyst or velocity burst invalidates regardless of age.
CREATE TABLE IF NOT EXISTS simmer_research_cache (
    symbol             VARCHAR PRIMARY KEY,
    sentiment_score    DOUBLE,      -- trailing 5-session weighted mean, -1..+1
    sentiment_n        INTEGER,     -- headline count: distinguishes "0.0 balanced"
                                    -- from "0.0 no news"
    sentiment_horizon_days INTEGER, -- soonest expected impact across the window
                                    -- (MIN over headlines); 999 = undated. The
                                    -- engine gates sentiment out when this
                                    -- exceeds the tenor.
    velocity_p         DOUBLE,      -- NB upper-tail p-value
    velocity_tier      VARCHAR,     -- none | warn | alert
    catalyst_flags     VARCHAR,     -- JSON: earnings/ex-div/8-K items in window
    catalyst_blocking  BOOLEAN,
    iv_rank            DOUBLE,
    iv_percentile      DOUBLE,
    iv_rv_ratio        DOUBLE,
    vrp_xsect_pct      DOUBLE,      -- cross-sectional VRP percentile (cold-start path)
    vol_oi_ratio       DOUBLE,
    oi_delta           DOUBLE,
    pcr_volume         DOUBLE,
    short_interest     DOUBLE,      -- v1.1
    days_to_cover      DOUBLE,      -- v1.1
    news_at            TIMESTAMP,
    catalyst_at        TIMESTAMP,
    daily_at           TIMESTAMP,   -- IV rank / RV / OI-delta group
    flow_at            TIMESTAMP,
    updated_at         TIMESTAMP
);

-- The engine's vol inputs must SURVIVE the cache round-trip: transient
-- underscore keys are stripped before upsert, so RV and the IV-history series
-- are persisted here and re-hydrated on read (found live: every cache-hit
-- sweep fed the engine an empty vol block and vetoed vrp_unavailable).
ALTER TABLE simmer_research_cache ADD COLUMN IF NOT EXISTS rv20_yz         DOUBLE;
ALTER TABLE simmer_research_cache ADD COLUMN IF NOT EXISTS rv20_cc         DOUBLE;
ALTER TABLE simmer_research_cache ADD COLUMN IF NOT EXISTS iv_history_json VARCHAR;
ALTER TABLE simmer_research_cache ADD COLUMN IF NOT EXISTS ohlc_json       VARCHAR;
ALTER TABLE simmer_research_cache ADD COLUMN IF NOT EXISTS closes_json     VARCHAR;
-- The listeners' one-shot burst (spec §18.17): the confirmed item whose
-- velocity "alert" already fired, so the same move never fires it twice (a
-- restart included).
ALTER TABLE simmer_research_cache ADD COLUMN IF NOT EXISTS velocity_alert_id VARCHAR;

-- Tier-2 readiness: keyed (symbol, expiration, ts). Recomputed EVERY sweep and
-- never served from cache across sweeps -- the chain moves, and a stale "ready"
-- would recommend a spread whose credit has since collapsed.
CREATE SEQUENCE IF NOT EXISTS seq_simmer_readiness;
CREATE TABLE IF NOT EXISTS simmer_readiness (
    id                BIGINT    PRIMARY KEY DEFAULT nextval('seq_simmer_readiness'),
    ts                TIMESTAMP NOT NULL,
    symbol            VARCHAR   NOT NULL,
    expiration        DATE      NOT NULL,
    spot              DOUBLE,
    score             DOUBLE,             -- 0-100 composite, NULL when vetoed
    vetoed            BOOLEAN,
    veto_reasons      VARCHAR,            -- JSON array of gate keys that tripped
    components        VARCHAR,            -- JSON: per-component sub-scores
    regime            VARCHAR,            -- calm | risk_off | stressed
    structure         VARCHAR,            -- bull_put | bear_call | iron_condor
    short_strike      DOUBLE,
    long_strike       DOUBLE,
    width             DOUBLE,
    credit_mid        DOUBLE,             -- advertised
    credit_fill       DOUBLE,             -- achievable-fill estimate (what we rank on)
    max_loss          DOUBLE,
    pop_breakeven     DOUBLE,             -- POP at the BREAKEVEN, not the short strike
    expected_value    DOUBLE,             -- payoff-integrated, not the binary formula
    alpha             DOUBLE,             -- EV / MaxLoss
    engine_version    VARCHAR,
    settings_fingerprint VARCHAR          -- hash of the resolved engine settings
);
CREATE INDEX IF NOT EXISTS idx_simmer_readiness_lookup
    ON simmer_readiness (symbol, expiration, ts);
ALTER TABLE simmer_readiness ADD COLUMN IF NOT EXISTS settings_fingerprint VARCHAR;

-- Earnings-bias cache (Simmer's opt-in "earnings mode"). Written by the
-- standalone earnings analyzer (app/earnings_engine.py) only when an expiry
-- falls in an earnings window; keyed (symbol, earnings_date) so a card toggle-off
-- never loses the work and toggle-on is instant. News-driven in phase 1. This is
-- a VERDICT store (bias/direction/confidence) — it holds no options data.
CREATE TABLE IF NOT EXISTS simmer_earnings_bias (
    symbol          VARCHAR NOT NULL,
    earnings_date   VARCHAR NOT NULL,   -- ISO date of the resolved earnings event
    direction       VARCHAR,            -- bullish | bearish | neutral
    confidence      DOUBLE,             -- 0..1
    go              BOOLEAN,            -- analyzer's "worth selling into" verdict
    rationale       VARCHAR,            -- short prose (Gemini)
    headline_count  INTEGER,
    reasons         VARCHAR,            -- JSON array of degrade reasons (no keys, thin news…)
    source          VARCHAR,            -- news (phase 1) | news+fundamentals (later)
    computed_at     TIMESTAMP,
    updated_at      TIMESTAMP,
    PRIMARY KEY (symbol, earnings_date)
);

-- Scored headlines, deduped by cluster. Cache by article id so the same wire
-- story is never re-scored -- this is the main LLM cost control.
CREATE TABLE IF NOT EXISTS simmer_news (
    article_id     VARCHAR PRIMARY KEY,
    symbol         VARCHAR   NOT NULL,
    cluster_key    VARCHAR,            -- 3-shingle hash; counts clusters, not articles
    headline       VARCHAR,
    source         VARCHAR,
    url            VARCHAR,
    published_at   TIMESTAMP,
    sentiment      DOUBLE,             -- -1..+1, clamped server-side
    confidence     DOUBLE,
    impact_within_days INTEGER,      -- soonest day count the impact is expected;
                                     -- 999 = undated. Gates a headline OUT of
                                     -- short-dated trades: a quarters-away worry
                                     -- must not move a 2-DTE verdict.
    model          VARCHAR,            -- model id: scores are NOT reproducible
    scored_at      TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_simmer_news_symbol_pub
    ON simmer_news (symbol, published_at);
CREATE INDEX IF NOT EXISTS idx_simmer_news_cluster
    ON simmer_news (symbol, cluster_key, published_at);

-- Binary events. acceptance_at (NOT filing_date) is authoritative: an
-- after-hours 8-K carries the NEXT business day's filing date, and that is
-- exactly the filing that gaps the underlying at tomorrow's open.
CREATE TABLE IF NOT EXISTS simmer_catalysts (
    id             VARCHAR PRIMARY KEY,   -- accession no. / vendor id / synthetic
    symbol         VARCHAR   NOT NULL,
    event_type     VARCHAR   NOT NULL,    -- earnings | sec_filing | ex_div | macro
    event_date     DATE,
    session        VARCHAR,               -- bmo | amc | dmh | unknown
    confirmed      BOOLEAN,               -- false => treat as a DISTRIBUTION, block the week
    blocking       BOOLEAN,               -- hard-block item (4.02/1.03/3.01/4.01/NT/424B)
    detail         VARCHAR,               -- JSON: 8-K item numbers, vendor payload
    source         VARCHAR,
    acceptance_at  TIMESTAMP,
    created_at     TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_simmer_catalysts_symbol_date
    ON simmer_catalysts (symbol, event_date);

-- Paper outcomes: did the short strike hold? Recorded from the moment the engine
-- starts emitting, and keyed to the ENGINE's verdict -- never to any user's
-- filtered view -- so calibration stays comparable across configurations.
CREATE TABLE IF NOT EXISTS simmer_outcomes (
    readiness_id      BIGINT PRIMARY KEY,
    symbol            VARCHAR NOT NULL,
    expiration        DATE    NOT NULL,
    evaluated_at      TIMESTAMP,
    spot_at_expiry    DOUBLE,
    short_strike      DOUBLE,
    held              BOOLEAN,            -- short strike never breached at expiry
    touched           BOOLEAN,            -- breached intraday at any point
    max_adverse_pct   DOUBLE,
    score_at_entry    DOUBLE,
    components        VARCHAR,            -- snapshot, so components can be retired
    engine_version    VARCHAR,
    settings_fingerprint VARCHAR          -- hash of the resolved engine settings at entry
);
CREATE INDEX IF NOT EXISTS idx_simmer_outcomes_symbol
    ON simmer_outcomes (symbol, expiration);
ALTER TABLE simmer_outcomes ADD COLUMN IF NOT EXISTS settings_fingerprint VARCHAR;

-- Intraday ATM-IV snapshots — one row per market-hours sweep, per symbol.
-- Powers the short-tier `iv_change` signal (docs/simmer_path_a_spec.md "DTE-tiered rules + debit handoff" Section 1): is IV
-- richening into a catalyst (GO) or bleeding out post-event (veto)? DISTINCT
-- from the once-a-day simmer_iv_history (an end-of-day rank) — this is
-- timestamped, same-session, and only written while the market is open.
CREATE TABLE IF NOT EXISTS simmer_iv_intraday (
    symbol   VARCHAR   NOT NULL,
    ts       TIMESTAMP NOT NULL,   -- snapshot instant (UTC)
    atm_iv   DOUBLE,               -- ATM IV at spot, same measure as iv_history.atm_iv
    PRIMARY KEY (symbol, ts)
);
CREATE INDEX IF NOT EXISTS idx_simmer_iv_intraday_symbol
    ON simmer_iv_intraday (symbol, ts);

-- Exactly-once ledger for Pub/Sub topic publishes (app/simmer_events.py). Keyed
-- on the DETERMINISTIC event_id (SMR-<SYM>-<YYMMDD>-<expiryYYMMDD>-<state>), so a
-- transition re-seen across sweeps or watched by many users publishes to the
-- topic ONCE per (symbol, expiry, state, UTC day). Email fan-out is per-user and
-- is NOT gated by this table.
CREATE TABLE IF NOT EXISTS simmer_published_events (
    event_id    VARCHAR PRIMARY KEY,
    symbol      VARCHAR,
    expiration  VARCHAR,
    state       VARCHAR,          -- watch_entered | ready
    fired_at    TIMESTAMP,
    takeaways   VARCHAR           -- JSON: {symbol, expiry, state, score, structure, decision}
);
"""
# Torque news-signal idempotency / order correlation / watcher persistence
# live in Supabase (news_reactor_signals / torque_orders / torque_watchers —
# see supabase/migrations/0014_torque_signal_persistence.sql), not here.
# DuckDB is single-process by design and cannot safely be shared across
# multiple backend containers, which this state needs to survive.

_STRIKE_PROFILE_COLS = (
    "symbol", "enabled", "long_delta_lo", "long_delta_hi", "long_offset_pts",
    "short_min_delta", "min_width_pts", "max_width_pts", "target_source",
    "round_snap", "min_oi", "min_vol",
)


# One graded row per PICK EPISODE.
#
# The poller writes a bias_decisions row every poll, so a pick that stays on
# screen for 45 minutes produces ~170 graded rows while one that dies in 30s
# produces two. Counting each row as a separate trade makes the win rate a
# measure of how long a pick lingered rather than how often the engine was
# right — and picks linger when conditions are calm, so it flatters itself.
# (Measured on a live session: 7 picks out of 103 supplied half of all rows.)
#
# An EPISODE is a contiguous run of polls holding the same pick. It is graded
# ONCE, by its LAST grade before the pick changed — "how did this idea end up".
# Re-grading every poll still happens and still drives the live position
# readout; this view is only what the win rate and the regime counters read.
#
# Notes:
#   * runs are cut over ALL decisions, including no-pick polls, so pick A →
#     no pick → pick A counts as two ideas rather than one merged run;
#   * the newest episode per symbol is EXCLUDED — it is the pick still on
#     screen, and an idea in progress has no final result yet;
#   * legacy spot-diff rows (NULL favorable_delta) stay excluded, as before;
#   * a run shorter than `min_dwell` polls is DROPPED. The engine's top pick
#     flickers — it can change and change back within a minute — and grading a
#     32-second flicker scores a trade nobody could have taken. The same dwell
#     gates the Matrix `pick_selected` chip (app/matrix_signals.py), so what the
#     product announces and what the win rate counts are the same population.
_EPISODE_CTE = """
    WITH marked AS (
        SELECT bd.id, bd.ts, bd.symbol, bd.pick_legs,
               CASE WHEN bd.pick_legs IS DISTINCT FROM
                         LAG(bd.pick_legs) OVER (PARTITION BY bd.symbol ORDER BY bd.ts)
                    THEN 1 ELSE 0 END AS chg
        FROM bias_decisions bd
        {since_filter}
    ),
    episodes AS (
        SELECT marked.*,
               SUM(chg) OVER (PARTITION BY symbol ORDER BY ts
                              ROWS UNBOUNDED PRECEDING) AS ep
        FROM marked
    ),
    graded AS (
        SELECT e.symbol, e.ep, e.ts, o.result
        FROM episodes e
        JOIN outcomes o ON o.decision_id = e.id
        WHERE e.pick_legs IS NOT NULL AND o.favorable_delta IS NOT NULL
    ),
    live AS (SELECT symbol, MAX(ep) AS live_ep FROM episodes GROUP BY symbol),
    -- How long each pick actually stood, counted over ALL polls in the run
    -- (graded or not) — the dwell filter below is about how long the engine
    -- held the idea, not how much of it happened to be graded.
    ep_len AS (
        SELECT symbol, ep, COUNT(*) AS polls FROM episodes GROUP BY symbol, ep
    ),
    episode_final AS (
        SELECT g.symbol AS symbol,
               ARG_MAX(g.result, g.ts) AS result,
               MAX(g.ts) AS ts
        FROM graded g
        JOIN live l ON l.symbol = g.symbol
        JOIN ep_len n ON n.symbol = g.symbol AND n.ep = g.ep
        WHERE g.ep < l.live_ep AND n.polls >= {min_dwell}
        GROUP BY g.symbol, g.ep
    )
"""


class Database:
    """Thin wrapper around a single DuckDB connection.
    DuckDB connections are NOT thread-safe; we serialize via Lock."""

    def __init__(self, path: Path | str):
        self.path = Path(os.path.expanduser(str(path)))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._conn: duckdb.DuckDBPyConnection | None = None

    # ---- compaction (db-prune → shrink the file on the next start) ----
    @property
    def compact_marker(self) -> Path:
        return self.path.with_name(self.path.name + ".compact")

    def _compact_if_requested(self) -> None:
        """DuckDB reuses freed blocks but rarely shrinks the file. After a real
        prune the route drops a marker; on the next start, BEFORE the database
        is opened for use, copy it into a fresh file (COPY FROM DATABASE — same
        tables, indexes, sequences) and swap it in. Any doubt → keep the
        original untouched and log."""
        marker = self.compact_marker
        if not marker.exists() or not self.path.exists():
            return
        tmp = self.path.with_name(self.path.name + ".compacting")
        wal = self.path.with_name(self.path.name + ".wal")
        before = self.path.stat().st_size
        try:
            if tmp.exists():
                tmp.unlink()
            con = duckdb.connect(str(self.path))
            try:
                con.execute("CHECKPOINT")
                name = con.execute("SELECT current_database()").fetchone()[0]
                lit = str(tmp).replace("'", "''")          # ATTACH takes no bound params
                con.execute(f"ATTACH '{lit}' AS _compact")
                con.execute(f'COPY FROM DATABASE "{name}" TO _compact')
                con.execute("DETACH _compact")
            finally:
                con.close()
            if wal.exists() and wal.stat().st_size > 0:
                raise RuntimeError("write-ahead log not empty after checkpoint")
            os.replace(tmp, self.path)
            if wal.exists():
                wal.unlink()
            _log.info("duckdb compacted %s: %.1f MB → %.1f MB", self.path.name,
                      before / 1e6, self.path.stat().st_size / 1e6)
        except Exception:
            _log.exception("duckdb compaction failed — keeping the original file")
            if tmp.exists():
                tmp.unlink()
        finally:
            marker.unlink(missing_ok=True)

    def connect(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            self._compact_if_requested()
            self._conn = duckdb.connect(str(self.path))
            self.migrate()
        return self._conn

    # Additive column migrations. `_SCHEMA` is all CREATE TABLE IF NOT EXISTS,
    # so a column added to an existing table there is invisible to any database
    # that already ran it — i.e. every production DB. These run every boot and
    # are no-ops once applied.
    _ADDITIVE_COLUMNS = (
        ("simmer_news", "impact_within_days", "INTEGER"),
        ("simmer_research_cache", "sentiment_horizon_days", "INTEGER"),
    )

    def migrate(self) -> None:
        if self._conn is None:
            self._conn = duckdb.connect(str(self.path))
        with self._lock:
            self._conn.execute(_SCHEMA)
            for table, col, coltype in self._ADDITIVE_COLUMNS:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {coltype}")
        self._seed_strike_profiles()

    # ── Strike profiles (debit smart-picker config) ──────────────────────────
    def _seed_strike_profiles(self) -> None:
        """Insert the built-in DEFAULT + SPX profiles on first run. Uses
        INSERT OR IGNORE so a user's later edits are never clobbered."""
        from .strike_profiles import SEED_PROFILES
        cols = ", ".join(_STRIKE_PROFILE_COLS)
        ph = ", ".join("?" for _ in _STRIKE_PROFILE_COLS)
        with self._lock:
            for p in SEED_PROFILES:
                row = p.to_row()
                self.connect().execute(
                    f"INSERT OR IGNORE INTO strike_profiles ({cols}, updated_at) "
                    f"VALUES ({ph}, now())",
                    [row.get(c) for c in _STRIKE_PROFILE_COLS],
                )

    def get_strike_profile(self, symbol: str) -> dict | None:
        with self._lock:
            cur = self.connect().execute(
                f"SELECT {', '.join(_STRIKE_PROFILE_COLS)} FROM strike_profiles WHERE symbol = ?",
                [symbol.upper()],
            )
            r = cur.fetchone()
        return dict(zip(_STRIKE_PROFILE_COLS, r)) if r else None

    def list_strike_profiles(self) -> list[dict]:
        with self._lock:
            cur = self.connect().execute(
                f"SELECT {', '.join(_STRIKE_PROFILE_COLS)} FROM strike_profiles ORDER BY symbol"
            )
            rows = cur.fetchall()
        return [dict(zip(_STRIKE_PROFILE_COLS, r)) for r in rows]

    def upsert_strike_profile(self, profile: dict) -> None:
        cols = ", ".join(_STRIKE_PROFILE_COLS)
        ph = ", ".join("?" for _ in _STRIKE_PROFILE_COLS)
        with self._lock:
            self.connect().execute(
                f"INSERT OR REPLACE INTO strike_profiles ({cols}, updated_at) "
                f"VALUES ({ph}, now())",
                [profile.get(c) for c in _STRIKE_PROFILE_COLS],
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # ---- retention (make db-prune → POST /internal/prune) ----
    PRUNE_TABLES = {
        # legacy Matrix engine: unused in levels mode (docs/open_items.md)
        "legacy": {"bias_decisions": "ts", "outcomes": "evaluated_at",
                   "outcome_daily_summary": "session_date"},
        # Simmer time series only (state tables are never pruned here); Simmer's
        # own DuckDB migration is separate work
        "simmer": {"simmer_readiness": "ts", "simmer_iv_intraday": "ts",
                   "simmer_news": "published_at", "simmer_catalysts": "created_at",
                   "simmer_outcomes": "evaluated_at", "simmer_iv_history": "session_date"},
    }

    def prune(self, engine: str, before: datetime | None, *, skip: tuple = (),
              dry: bool = True) -> dict:
        """Delete `engine`'s rows older than `before` (None = every row) from
        its PRUNE_TABLES, minus `skip`. `dry` only counts. Returns
        {"tables": {name: rows}, "file_mb_before", "file_mb_after"}."""
        tables = self.PRUNE_TABLES.get(engine)
        if tables is None:
            raise ValueError(f"unknown engine {engine!r}")
        cutoff = None
        if before is not None:
            cutoff = before.astimezone(timezone.utc).replace(tzinfo=None) \
                if before.tzinfo else before
        size = lambda: round(self.path.stat().st_size / 1e6, 1) if self.path.exists() else 0.0
        out: dict = {"tables": {}, "file_mb_before": size()}
        with self._lock:
            con = self.connect()
            have = {r[0] for r in con.execute(
                "SELECT table_name FROM information_schema.tables").fetchall()}
            for t, col in tables.items():
                if t in skip or t not in have:
                    continue
                where, args = (f" WHERE {col} < ?", [cutoff]) if cutoff is not None else ("", [])
                n = con.execute(f"SELECT count(*) FROM {t}{where}", args).fetchone()[0]
                out["tables"][t] = int(n)
                if n and not dry:
                    self._rebuild_without(con, t, col, cutoff)
            if not dry:
                con.execute("CHECKPOINT")
                if any(out["tables"].values()):
                    self.compact_marker.touch()      # shrink the file on the next start
                    out["compact_on_restart"] = True
        out["file_mb_after"] = size()
        return out

    def _rebuild_without(self, con, table: str, col: str, cutoff) -> None:
        """Remove `table`'s rows older than `cutoff` (None = all) by REBUILDING
        it, never a bulk DELETE: a large DELETE on an indexed DuckDB table can
        fail inside the index ("Failed to delete all rows from index") as a
        FATAL error that invalidates the whole database for the process (seen
        2026-12-03 on bias_decisions). Keep the survivors in a temp table, drop
        the table (and its indexes), recreate it from _SCHEMA + the additive
        columns, put the survivors back — one transaction. Caller holds _lock."""
        con.execute("BEGIN TRANSACTION")
        try:
            cols = None
            if cutoff is not None:
                con.execute(f"CREATE TEMP TABLE _prune_keep AS SELECT * FROM {table} "
                            f"WHERE {col} >= ?", [cutoff])
                cols = [r[0] for r in con.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = '_prune_keep' ORDER BY ordinal_position").fetchall()]
            con.execute(f"DROP TABLE {table}")
            con.execute(_SCHEMA)                      # CREATE … IF NOT EXISTS: only `table` is new
            for t, c, typ in self._ADDITIVE_COLUMNS:
                if t == table:
                    con.execute(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS {c} {typ}")
            if cols:
                cl = ", ".join(cols)
                con.execute(f"INSERT INTO {table} ({cl}) SELECT {cl} FROM _prune_keep")
            if cutoff is not None:
                con.execute("DROP TABLE _prune_keep")
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise

    def insert_bias_decision(self, row: dict) -> int:
        with self._lock:
            cur = self.connect().execute(
                """
                INSERT INTO bias_decisions
                  (ts, symbol, expiration, spot_at_decision, score, label, confidence,
                   put_wall_strike, put_wall_strength, put_wall_net_gex,
                   call_wall_strike, call_wall_strength, call_wall_net_gex,
                   recommended_strategies,
                   pick_legs, pick_entry_mid, pick_spread_type, pick_strategy)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                [
                    row["ts"], row["symbol"], row["expiration"], row["spot_at_decision"],
                    row.get("score"), row.get("label"), row.get("confidence"),
                    row.get("put_wall_strike"), row.get("put_wall_strength"), row.get("put_wall_net_gex"),
                    row.get("call_wall_strike"), row.get("call_wall_strength"), row.get("call_wall_net_gex"),
                    row.get("recommended_strategies"),
                    row.get("pick_legs"), row.get("pick_entry_mid"),
                    row.get("pick_spread_type"), row.get("pick_strategy"),
                ],
            )
            (new_id,) = cur.fetchone()
            return int(new_id)

    def insert_outcome(self, row: dict) -> None:
        with self._lock:
            self.connect().execute(
                """
                INSERT INTO outcomes
                  (decision_id, evaluated_at, spot_at_eval, elapsed_minutes,
                   predicted_direction, actual_move_pct, result,
                   entry_net_premium, eval_net_premium, favorable_delta,
                   friction_band, spread_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    row["decision_id"], row["evaluated_at"], row["spot_at_eval"], row["elapsed_minutes"],
                    row.get("predicted_direction"), row.get("actual_move_pct"), row.get("result"),
                    row.get("entry_net_premium"), row.get("eval_net_premium"),
                    row.get("favorable_delta"), row.get("friction_band"), row.get("spread_type"),
                ],
            )

    def fetch_pending_evaluations(self, eval_window_min: int) -> list[tuple]:
        with self._lock:
            cur = self.connect().execute(
                """
                SELECT bd.id, bd.ts, bd.symbol, bd.spot_at_decision, bd.label, bd.score,
                       bd.pick_legs, bd.pick_entry_mid, bd.pick_spread_type, bd.pick_strategy
                FROM bias_decisions bd
                LEFT JOIN outcomes o ON o.decision_id = bd.id
                WHERE o.decision_id IS NULL
                  AND bd.pick_legs IS NOT NULL
                  AND bd.ts <= CURRENT_TIMESTAMP - INTERVAL (?) MINUTE
                ORDER BY bd.ts ASC
                """,
                [eval_window_min],
            )
            return cur.fetchall()

    def fetch_accuracy(self, symbol: str, window: int, min_dwell: int = 1) -> dict:
        """Rolling win/loss/neutral over the last `window` PICK EPISODES.

        One row per idea (see _EPISODE_CTE), not one per poll, so `window`
        counts decisions the engine actually made rather than how many times
        a single held pick was re-checked.
        """
        with self._lock:
            cur = self.connect().execute(
                _EPISODE_CTE.format(since_filter="", min_dwell=int(min_dwell)) + """
                , recent AS (
                    SELECT result FROM episode_final
                    WHERE symbol = ?
                    ORDER BY ts DESC
                    LIMIT ?
                )
                SELECT
                    COUNT(*) AS n,
                    SUM(CASE WHEN result = 'win' THEN 1 ELSE 0 END) AS wins,
                    SUM(CASE WHEN result = 'loss' THEN 1 ELSE 0 END) AS losses,
                    SUM(CASE WHEN result = 'neutral' THEN 1 ELSE 0 END) AS neutrals
                FROM recent
                """,
                [symbol, window],
            )
            row = cur.fetchone()
            n, wins, losses, neutrals = (row or (0, 0, 0, 0))
            n = int(n or 0)
            wins = int(wins or 0)
            losses = int(losses or 0)
            neutrals = int(neutrals or 0)
            accuracy = (wins / n * 100) if n > 0 else 0.0
            return {
                "n": n,
                "wins": wins,
                "losses": losses,
                "neutrals": neutrals,
                "accuracy_pct": round(accuracy, 1),
            }

    def fetch_pick_run(self, symbol: str, pick_legs: str, since,
                       limit: int = 5000) -> dict | None:
        """How one specific pick's run ended — the outcome of a pick Matrix
        publicly announced (matrix_signals ``pick_result``).

        Walks this symbol's decisions from ``since`` and takes the first
        contiguous run whose ``pick_legs`` equals the given value — the same
        run the win rate calls an episode (db._EPISODE_CTE). Returns None when
        the pick never appears, else::

            closed      the engine has moved to a different pick
            polls       how many polls the run held
            first_ts / last_ts
            final       the LAST graded row of the run (same "how did this idea
                        end up" grade the episode view uses), or None
            last_graded whether the run's final poll has itself been graded yet
                        — the result isn't final until it has
        """
        with self._lock:
            cur = self.connect().execute(
                """
                SELECT bd.ts, bd.pick_legs, o.result, o.entry_net_premium,
                       o.eval_net_premium, o.favorable_delta, o.evaluated_at
                FROM bias_decisions bd
                LEFT JOIN outcomes o
                  ON o.decision_id = bd.id AND o.favorable_delta IS NOT NULL
                WHERE bd.symbol = ? AND bd.ts >= ?
                ORDER BY bd.ts ASC
                LIMIT ?
                """,
                [symbol, since, limit],
            )
            rows = cur.fetchall()
        run: list[tuple] = []
        closed = False
        for r in rows:
            if r[1] == pick_legs:
                run.append(r)
            elif run:            # the pick changed after its run began
                closed = True
                break
        if not run:
            return None
        graded = [r for r in run if r[2] is not None]
        final = None
        if graded:
            g = graded[-1]
            final = {"result": g[2], "entry_net_premium": g[3],
                     "eval_net_premium": g[4], "favorable_delta": g[5],
                     "evaluated_at": _utc_iso(g[6]), "decision_ts": _utc_iso(g[0])}
        return {
            "closed": closed,
            "polls": len(run),
            "first_ts": run[0][0],
            "last_ts": run[-1][0],
            "final": final,
            "last_graded": run[-1][2] is not None,
        }

    def fetch_recent_outcomes(self, symbol: str, limit: int = 10) -> list[dict]:
        with self._lock:
            cur = self.connect().execute(
                """
                SELECT bd.id, bd.ts, bd.label, bd.spot_at_decision,
                       o.evaluated_at, o.spot_at_eval, o.actual_move_pct,
                       o.predicted_direction, o.result,
                       bd.pick_strategy, o.spread_type,
                       o.entry_net_premium, o.eval_net_premium,
                       o.favorable_delta, o.friction_band
                FROM bias_decisions bd
                JOIN outcomes o ON o.decision_id = bd.id
                -- Spread-outcome grades only (NULL favorable_delta = legacy spot-diff row).
                WHERE bd.symbol = ? AND o.favorable_delta IS NOT NULL
                ORDER BY o.evaluated_at DESC
                LIMIT ?
                """,
                [symbol, limit],
            )
            cols = ['id', 'ts', 'label', 'spot_at_decision',
                    'evaluated_at', 'spot_at_eval', 'actual_move_pct',
                    'predicted_direction', 'result',
                    'pick_strategy', 'spread_type',
                    'entry_net_premium', 'eval_net_premium',
                    'favorable_delta', 'friction_band']
            out = [dict(zip(cols, row)) for row in cur.fetchall()]
            # Timestamps are stored as naive-UTC; emit them as explicit UTC ISO
            # (…Z) so the browser's new Date() parses the correct instant and
            # localizes it, instead of misreading a bare "T19:59" as local time.
            for r in out:
                for k in ("ts", "evaluated_at"):
                    r[k] = _utc_iso(r.get(k))
            return out

    def fetch_regime_replay(self, per_symbol: int = 200, since=None,
                            min_dwell: int = 1) -> list[tuple]:
        """Recent PICK-EPISODE results per symbol, oldest→newest, for rebuilding
        the in-memory regime counters (see evaluator.rehydrate_regime).

        Returns (symbol, result) tuples — one per idea, not one per poll. That
        distinction is the whole point of the streak: "3 losses in a row" must
        mean three picks that went wrong, not one held pick showing red at three
        consecutive 15s re-checks (~48 seconds of a single trade).

        `since` scopes the replay to the current session — yesterday's streak is
        a different market regime. Only the last `per_symbol` episodes of each
        ticker are replayed; any opposite result resets the counter, so that is
        far more than enough to reproduce the live streak.
        """
        since_filter = "WHERE bd.ts >= ?" if since is not None else ""
        params: list = [since] if since is not None else []
        params.append(per_symbol)
        with self._lock:
            cur = self.connect().execute(
                _EPISODE_CTE.format(since_filter=since_filter, min_dwell=int(min_dwell)) + """
                SELECT symbol, result FROM (
                    SELECT symbol, result, ts,
                           ROW_NUMBER() OVER (
                               PARTITION BY symbol ORDER BY ts DESC
                           ) AS rn
                    FROM episode_final
                )
                WHERE rn <= ?
                ORDER BY symbol ASC, rn DESC
                """,
                params,
            )
            return cur.fetchall()

    def fetch_session_picks(self, symbol: str, start, end, min_dwell: int = 1) -> list[dict]:
        """Every pick the engine made for ``symbol`` in [start, end) with its
        FINAL graded result — one row per pick, the same unit the win rate uses
        (a run of polls holding the same legs, graded by its last grade; runs
        shorter than ``min_dwell`` polls are flickers and dropped). Oldest
        first. For the Matrix daily summary."""
        with self._lock:
            rows = self.connect().execute(
                """
                WITH marked AS (
                    SELECT bd.id, bd.ts, bd.pick_legs, bd.pick_strategy,
                           CASE WHEN bd.pick_legs IS DISTINCT FROM
                                     LAG(bd.pick_legs) OVER (ORDER BY bd.ts)
                                THEN 1 ELSE 0 END AS chg
                    FROM bias_decisions bd
                    WHERE bd.symbol = ? AND bd.ts >= ? AND bd.ts < ?
                ),
                runs AS (
                    SELECT marked.*, SUM(chg) OVER (ORDER BY ts ROWS UNBOUNDED PRECEDING) AS run
                    FROM marked
                ),
                agg AS (
                    SELECT run, ANY_VALUE(pick_strategy) AS strategy, COUNT(*) AS polls,
                           MIN(ts) AS first_ts, MAX(ts) AS last_ts
                    FROM runs WHERE pick_legs IS NOT NULL GROUP BY run
                ),
                res AS (
                    SELECT r.run, ARG_MAX(o.result, r.ts) AS result
                    FROM runs r JOIN outcomes o ON o.decision_id = r.id
                    WHERE r.pick_legs IS NOT NULL AND o.favorable_delta IS NOT NULL
                    GROUP BY r.run
                )
                SELECT a.strategy, x.result, a.polls, a.first_ts, a.last_ts
                FROM agg a JOIN res x USING (run)
                WHERE a.polls >= ?
                ORDER BY a.first_ts
                """,
                [symbol, start, end, int(min_dwell)],
            ).fetchall()
        return [{"strategy": r[0] or "unknown", "result": r[1], "polls": r[2],
                 "first_ts": r[3], "last_ts": r[4]} for r in rows]

    def fetch_session_coverage(self, symbol: str, start, end) -> dict:
        """How well the engine watched ``symbol`` in [start, end): first/last
        poll and the longest gap between polls, in minutes."""
        with self._lock:
            ts = [r[0] for r in self.connect().execute(
                "SELECT ts FROM bias_decisions WHERE symbol = ? AND ts >= ? AND ts < ? ORDER BY ts",
                [symbol, start, end]).fetchall()]
        if not ts:
            return {"polls": 0, "first_ts": None, "last_ts": None, "max_gap_min": None}
        gap = max(((b - a).total_seconds() / 60.0 for a, b in zip(ts, ts[1:])), default=0.0)
        return {"polls": len(ts), "first_ts": ts[0], "last_ts": ts[-1], "max_gap_min": round(gap, 1)}

    def fetch_graded_for_archive(self, before) -> list[tuple]:
        """(symbol, ts, result) for every graded outcome with bd.ts < `before`
        (a UTC datetime = start of today ET). Feeds the end-of-day rollup; the
        caller buckets by ET calendar date (done in Python so the day boundary
        matches the rest of the regime logic — no DuckDB tz math)."""
        with self._lock:
            cur = self.connect().execute(
                """
                SELECT bd.symbol, bd.ts, o.result
                FROM bias_decisions bd
                JOIN outcomes o ON o.decision_id = bd.id
                WHERE o.favorable_delta IS NOT NULL AND bd.ts < ?
                ORDER BY bd.symbol ASC, bd.ts ASC
                """,
                [before],
            )
            return cur.fetchall()

    def summarized_pairs(self) -> set[tuple]:
        """Set of (session_date_iso, symbol) already rolled up — so archival only
        computes days it hasn't seen (idempotent, cheap on repeat runs)."""
        with self._lock:
            cur = self.connect().execute(
                "SELECT session_date, symbol FROM outcome_daily_summary"
            )
            out = set()
            for d, sym in cur.fetchall():
                out.add((d.isoformat() if hasattr(d, "isoformat") else str(d), sym))
            return out

    # ────────────────────────────────────────────────────────────────────────
    # Simmer (Phase 2) — every method resolves the connection BEFORE taking
    # self._lock: Database.connect() migrates under the (non-reentrant) lock on
    # first use, so `with self._lock: self.connect()` on a cold Database would
    # self-deadlock. See simmer_catalysts.persist_catalysts for the precedent.
    # All callers run these via asyncio.to_thread (DuckDB is sync).
    # ────────────────────────────────────────────────────────────────────────

    _SIMMER_RESEARCH_COLS = (
        "symbol", "sentiment_score", "sentiment_n", "sentiment_horizon_days",
        "velocity_p", "velocity_tier",
        "catalyst_flags", "catalyst_blocking", "iv_rank", "iv_percentile",
        "iv_rv_ratio", "vrp_xsect_pct", "vol_oi_ratio", "oi_delta", "pcr_volume",
        "short_interest", "days_to_cover", "news_at", "catalyst_at", "daily_at",
        "flow_at", "rv20_yz", "rv20_cc", "iv_history_json", "ohlc_json",
        "closes_json", "velocity_alert_id",
    )

    def upsert_simmer_research(self, row: dict) -> None:
        """Tier-1 research cache upsert (PK symbol). Keys not present in `row`
        are written as NULL — pass the merged row, not a partial delta."""
        conn = self.connect()
        cols = ", ".join(self._SIMMER_RESEARCH_COLS)
        ph = ", ".join("?" for _ in self._SIMMER_RESEARCH_COLS)
        params = [row.get(c) for c in self._SIMMER_RESEARCH_COLS]
        params[0] = str(row["symbol"]).upper()
        with self._lock:
            conn.execute(
                f"INSERT OR REPLACE INTO simmer_research_cache ({cols}, updated_at) "
                f"VALUES ({ph}, now())",
                params,
            )

    def get_simmer_research(self, symbol: str) -> dict | None:
        conn = self.connect()
        cols = self._SIMMER_RESEARCH_COLS + ("updated_at",)
        with self._lock:
            cur = conn.execute(
                f"SELECT {', '.join(cols)} FROM simmer_research_cache WHERE symbol = ?",
                [str(symbol).upper()],
            )
            r = cur.fetchone()
        return dict(zip(cols, r)) if r else None

    _SIMMER_EARNINGS_COLS = (
        "symbol", "earnings_date", "direction", "confidence", "go", "rationale",
        "headline_count", "reasons", "source", "computed_at",
    )

    def upsert_simmer_earnings_bias(self, row: dict) -> None:
        """Earnings-bias cache upsert (PK symbol+earnings_date). `reasons` is a
        JSON string; pass the whole row, not a partial delta."""
        conn = self.connect()
        cols = ", ".join(self._SIMMER_EARNINGS_COLS)
        ph = ", ".join("?" for _ in self._SIMMER_EARNINGS_COLS)
        params = [row.get(c) for c in self._SIMMER_EARNINGS_COLS]
        params[0] = str(row["symbol"]).upper()
        with self._lock:
            conn.execute(
                f"INSERT OR REPLACE INTO simmer_earnings_bias ({cols}, updated_at) "
                f"VALUES ({ph}, now())",
                params,
            )

    def get_simmer_earnings_bias(self, symbol: str, earnings_date: str) -> dict | None:
        conn = self.connect()
        cols = self._SIMMER_EARNINGS_COLS + ("updated_at",)
        with self._lock:
            cur = conn.execute(
                f"SELECT {', '.join(cols)} FROM simmer_earnings_bias "
                f"WHERE symbol = ? AND earnings_date = ?",
                [str(symbol).upper(), str(earnings_date)],
            )
            r = cur.fetchone()
        return dict(zip(cols, r)) if r else None

    _SIMMER_READINESS_COLS = (
        "ts", "symbol", "expiration", "spot", "score", "vetoed", "veto_reasons",
        "components", "regime", "structure", "short_strike", "long_strike",
        "width", "credit_mid", "credit_fill", "max_loss", "pop_breakeven",
        "expected_value", "alpha", "engine_version", "settings_fingerprint",
    )

    def insert_simmer_readiness(self, row: dict) -> int:
        """Tier-2 readiness row (one per sweep per (symbol, expiration)).
        Returns the new id so the paper-outcome evaluator can key on it."""
        conn = self.connect()
        cols = ", ".join(self._SIMMER_READINESS_COLS)
        ph = ", ".join("?" for _ in self._SIMMER_READINESS_COLS)
        with self._lock:
            cur = conn.execute(
                f"INSERT INTO simmer_readiness ({cols}) VALUES ({ph}) RETURNING id",
                [row.get(c) for c in self._SIMMER_READINESS_COLS],
            )
            (new_id,) = cur.fetchone()
            return int(new_id)

    def latest_simmer_readiness_all(self) -> list[dict]:
        """Newest readiness row per (symbol, expiration) — the watcher's startup
        rehydration source. A restart or a market-closed idle period must NOT
        hide results that are sitting on disk: signed-in users see their
        tickers' last computed analysis regardless of process lifetime."""
        conn = self.connect()
        cols = ("id",) + self._SIMMER_READINESS_COLS
        with self._lock:
            cur = conn.execute(
                f"SELECT {', '.join(cols)} FROM simmer_readiness r "
                "WHERE ts = (SELECT max(ts) FROM simmer_readiness r2 "
                "            WHERE r2.symbol = r.symbol AND r2.expiration = r.expiration) "
                "ORDER BY symbol, expiration",
            )
            rows = cur.fetchall()
        out = []
        for r in rows:
            d = dict(zip(cols, r))
            d["ts"] = _utc_iso(d.get("ts"))
            out.append(d)
        return out

    def latest_simmer_readiness(self, symbol: str, expiration) -> dict | None:
        conn = self.connect()
        cols = ("id",) + self._SIMMER_READINESS_COLS
        with self._lock:
            cur = conn.execute(
                f"SELECT {', '.join(cols)} FROM simmer_readiness "
                "WHERE symbol = ? AND expiration = ? ORDER BY ts DESC LIMIT 1",
                [str(symbol).upper(), expiration],
            )
            r = cur.fetchone()
        if not r:
            return None
        out = dict(zip(cols, r))
        out["ts"] = _utc_iso(out.get("ts"))
        return out

    def simmer_readiness_history(self, symbol: str, days: int = 30,
                                 limit: int = 240,
                                 bucket: str = "day") -> list[dict]:
        """Readiness sweeps for one symbol over the last `days`, oldest first,
        each carrying its paper outcome if one has been evaluated.

        Powers the expanded card's history chart. Three deliberate choices:

          * LEFT JOIN, not INNER — a sweep only gets an outcome row once its
            expiry has passed and the evaluator has run, so an inner join would
            silently drop everything recent, i.e. exactly what the user is
            looking at.
          * Vetoed sweeps are KEPT (score is NULL for them). The refusals are the
            product; charting only the scored rows would draw a flattering line
            through the gaps.
          * ORDER BY ts ASC so the caller can render left-to-right without
            re-sorting, but LIMIT needs the newest N — hence the subquery.

        bucket="day" (default) collapses to ONE row per US/Eastern calendar day.
        Eastern, not UTC: `ts` is stored naive-UTC, so a sweep at 8:42 PM ET lands
        on the NEXT UTC date and a single trading day was being split across two
        bars — visible as a bar labelled 8/31 sitting in the 9/01 bucket.
        The double AT TIME ZONE is required and not redundant: the first reads the
        naive value AS UTC, the second converts that instant to Eastern. A single
        `AT TIME ZONE 'America/New_York'` INTERPRETS the naive value as Eastern,
        which is the opposite of what is wanted and silently changes nothing. The watcher
        sweeps every ~5 minutes, so a raw 30-day window is ~8,600 rows; the old
        raw+LIMIT 240 quietly returned the last ~20 HOURS while the UI labelled
        it "last 30d", and 240 bars in a ~370px plot render sub-pixel. Within a
        day we keep the row that carries a paper outcome if there is one (those
        are the trust markers and must never be bucketed away), else the day's
        last sweep — its closing verdict. bucket="raw" returns every sweep.
        """
        base = """
            SELECT r.id, r.ts, r.expiration, r.score, r.vetoed,
                   r.veto_reasons, r.regime, r.structure,
                   r.short_strike, r.long_strike, r.credit_fill,
                   r.pop_breakeven, r.expected_value,
                   o.held, o.touched, o.max_adverse_pct, o.evaluated_at
              FROM simmer_readiness r
              LEFT JOIN simmer_outcomes o ON o.readiness_id = r.id
             WHERE r.symbol = ?
               AND r.ts >= now() - CAST(? AS INTERVAL)
        """
        if bucket == "raw":
            sql = f"SELECT * FROM ({base} ORDER BY r.ts DESC LIMIT ?) ORDER BY ts ASC"
        else:
            # One row per day: prefer a row with an outcome, else the last sweep.
            sql = f"""
                SELECT * FROM (
                    SELECT * FROM (
                        SELECT *, ROW_NUMBER() OVER (
                                     PARTITION BY CAST(
                                         (ts AT TIME ZONE 'UTC')
                                             AT TIME ZONE 'America/New_York' AS DATE)
                                     ORDER BY (held IS NOT NULL) DESC, ts DESC
                                 ) AS rn
                          FROM ({base}) t
                    ) WHERE rn = 1
                    ORDER BY ts DESC LIMIT ?
                ) ORDER BY ts ASC
            """
        conn = self.connect()
        with self._lock:
            cur = conn.execute(
                sql, [str(symbol).upper(), f"{int(days)} days", int(limit)])
            cols = [c[0] for c in cur.description]
            rows = cur.fetchall()
        out = []
        for r in rows:
            d = dict(zip(cols, r))
            d.pop("rn", None)          # window-function helper, not payload
            d["ts"] = _utc_iso(d.get("ts"))
            d["evaluated_at"] = _utc_iso(d.get("evaluated_at"))
            if d.get("expiration") is not None:
                d["expiration"] = str(d["expiration"])
            out.append(d)
        return out

    _SIMMER_IV_COLS = (
        "session_date", "symbol", "atm_iv", "atm_iv_xern", "iv60", "iv90",
        "rv20_yz", "rv20_cc", "open_px", "high_px", "low_px", "close_px",
        "skew_25d",
    )

    def insert_simmer_iv_history(self, row: dict) -> None:
        """One row per (session_date, symbol). INSERT OR REPLACE keeps the daily
        job idempotent across restarts within the same session."""
        conn = self.connect()
        cols = ", ".join(self._SIMMER_IV_COLS)
        ph = ", ".join("?" for _ in self._SIMMER_IV_COLS)
        params = [row.get(c) for c in self._SIMMER_IV_COLS]
        params[1] = str(row["symbol"]).upper()
        with self._lock:
            conn.execute(
                f"INSERT OR REPLACE INTO simmer_iv_history ({cols}) VALUES ({ph})",
                params,
            )

    def fetch_simmer_iv_history(self, symbol: str, days: int) -> list[dict]:
        """Most recent `days` rows for `symbol`, returned OLDEST→NEWEST (the
        order the RV estimators and IV-percentile history expect)."""
        conn = self.connect()
        with self._lock:
            cur = conn.execute(
                f"SELECT {', '.join(self._SIMMER_IV_COLS)} FROM simmer_iv_history "
                "WHERE symbol = ? ORDER BY session_date DESC LIMIT ?",
                [str(symbol).upper(), int(days)],
            )
            rows = cur.fetchall()
        out = [dict(zip(self._SIMMER_IV_COLS, r)) for r in rows]
        out.reverse()
        return out

    def insert_simmer_iv_intraday(self, symbol: str, ts, atm_iv) -> None:
        """Append one intraday ATM-IV snapshot. INSERT OR REPLACE on
        (symbol, ts) so a re-run at the same instant is idempotent. `ts` may be a
        datetime (preferred) or an ISO string; DuckDB coerces either to
        TIMESTAMP."""
        conn = self.connect()
        with self._lock:
            conn.execute(
                "INSERT OR REPLACE INTO simmer_iv_intraday (symbol, ts, atm_iv) "
                "VALUES (?, ?, ?)",
                [str(symbol).upper(), ts, atm_iv],
            )

    def fetch_simmer_iv_intraday_today(self, symbol: str,
                                       session_date=None) -> list[dict]:
        """Today's snapshots for `symbol`, OLDEST→NEWEST. Rows are matched by the
        DATE of their `ts`; `session_date` (a date or ISO string) defaults to the
        current UTC date. During US market hours the UTC date equals the Eastern
        session date, so a caller may pass the Eastern date to be explicit."""
        conn = self.connect()
        day = (str(session_date)[:10] if session_date
               else datetime.now(timezone.utc).date().isoformat())
        with self._lock:
            cur = conn.execute(
                "SELECT symbol, ts, atm_iv FROM simmer_iv_intraday "
                "WHERE symbol = ? AND CAST(ts AS DATE) = CAST(? AS DATE) "
                "ORDER BY ts ASC",
                [str(symbol).upper(), day],
            )
            rows = cur.fetchall()
        out = []
        for r in rows:
            d = dict(zip(("symbol", "ts", "atm_iv"), r))
            d["ts"] = _utc_iso(d.get("ts"))
            out.append(d)
        return out

    def insert_simmer_published_event(self, row: dict) -> None:
        """Record one topic publish as the exactly-once key. INSERT OR REPLACE so
        a forced re-fire (admin tool) refreshes fired_at/takeaways rather than
        erroring on the PK."""
        conn = self.connect()
        takeaways = row.get("takeaways")
        if not isinstance(takeaways, str):
            takeaways = json.dumps(takeaways or {}, default=str)
        with self._lock:
            conn.execute(
                "INSERT OR REPLACE INTO simmer_published_events "
                "(event_id, symbol, expiration, state, fired_at, takeaways) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [str(row["event_id"]),
                 (str(row["symbol"]).upper() if row.get("symbol") else None),
                 row.get("expiration"), row.get("state"),
                 row.get("fired_at"), takeaways],
            )

    def simmer_published_event_exists(self, event_id: str) -> bool:
        """True when this event_id has already been published to the topic."""
        conn = self.connect()
        with self._lock:
            cur = conn.execute(
                "SELECT 1 FROM simmer_published_events WHERE event_id = ? LIMIT 1",
                [str(event_id)])
            return cur.fetchone() is not None

    # Torque news-signal idempotency / order correlation / watcher
    # persistence moved to Supabase (see app/supabase_admin.py:
    # claim_reflex_signal / insert_torque_order / upsert_torque_watcher /
    # get_active_torque_watchers / purge_stale_torque_records) — DuckDB is
    # single-process and cannot safely be shared across multiple backend
    # containers, which this state needs to survive.

    _SIMMER_OUTCOME_COLS = (
        "readiness_id", "symbol", "expiration", "evaluated_at", "spot_at_expiry",
        "short_strike", "held", "touched", "max_adverse_pct", "score_at_entry",
        "components", "engine_version", "settings_fingerprint",
    )

    def insert_simmer_outcome(self, row: dict) -> None:
        conn = self.connect()
        cols = ", ".join(self._SIMMER_OUTCOME_COLS)
        ph = ", ".join("?" for _ in self._SIMMER_OUTCOME_COLS)
        with self._lock:
            conn.execute(
                f"INSERT OR REPLACE INTO simmer_outcomes ({cols}) VALUES ({ph})",
                [row.get(c) for c in self._SIMMER_OUTCOME_COLS],
            )

    def fetch_pending_simmer_outcomes(self, as_of) -> list[dict]:
        """Readiness rows whose expiration has passed (< `as_of`, a date) and
        which have no outcome row yet.

        One row per (symbol, expiration): the LATEST row that actually carried a
        recommendation (short_strike NOT NULL) — the engine's final verdict
        before expiry. Grading every 5-minute sweep row of the same expiry would
        multiply the table ~78× per day for no additional information; earlier
        rows of a graded expiry are deliberately never returned."""
        conn = self.connect()
        cols = ("id", "ts", "symbol", "expiration", "spot", "score", "structure",
                "short_strike", "long_strike", "components", "engine_version")
        with self._lock:
            cur = conn.execute(
                f"""
                SELECT {', '.join(cols)} FROM (
                    SELECT r.*, ROW_NUMBER() OVER (
                        PARTITION BY r.symbol, r.expiration ORDER BY r.ts DESC
                    ) AS rn
                    FROM simmer_readiness r
                    WHERE r.expiration < ? AND r.short_strike IS NOT NULL
                )
                WHERE rn = 1
                  AND id NOT IN (SELECT readiness_id FROM simmer_outcomes)
                ORDER BY expiration ASC, symbol ASC
                """,
                [as_of],
            )
            rows = cur.fetchall()
        return [dict(zip(cols, r)) for r in rows]

    def fetch_simmer_outcome_summary(self) -> dict:
        """Aggregate paper-outcome stats — ENGINE verdicts only (outcome rows are
        keyed to readiness rows the watcher wrote without user settings)."""
        conn = self.connect()
        with self._lock:
            cur = conn.execute(
                """
                SELECT COALESCE(r.structure, 'unknown') AS structure,
                       COUNT(*) AS n,
                       SUM(CASE WHEN o.held THEN 1 ELSE 0 END) AS held,
                       SUM(CASE WHEN o.touched THEN 1 ELSE 0 END) AS touched,
                       AVG(o.score_at_entry) AS avg_score_at_entry
                FROM simmer_outcomes o
                LEFT JOIN simmer_readiness r ON r.id = o.readiness_id
                GROUP BY 1 ORDER BY 1
                """
            )
            rows = cur.fetchall()
        by_structure: dict[str, dict] = {}
        total_n = total_held = 0
        for structure, n, held, touched, avg_score in rows:
            n = int(n or 0)
            held = int(held or 0)
            by_structure[structure] = {
                "n": n,
                "held": held,
                "held_pct": round(held / n * 100.0, 1) if n else None,
                "touched": int(touched or 0),
                "avg_score_at_entry": round(float(avg_score), 2) if avg_score is not None else None,
            }
            total_n += n
            total_held += held
        return {
            "n": total_n,
            "held": total_held,
            "held_pct": round(total_held / total_n * 100.0, 1) if total_n else None,
            "by_structure": by_structure,
        }

    def upsert_daily_summary(self, row: dict) -> None:
        with self._lock:
            self.connect().execute(
                """
                INSERT OR REPLACE INTO outcome_daily_summary
                  (session_date, symbol, n, wins, losses, neutrals, accuracy_pct,
                   first_ts, last_ts, span_min, max_gap_min, coverage_pct,
                   complete, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    row["session_date"], row["symbol"], row["n"], row["wins"],
                    row["losses"], row["neutrals"], row.get("accuracy_pct"),
                    row.get("first_ts"), row.get("last_ts"), row.get("span_min"),
                    row.get("max_gap_min"), row.get("coverage_pct"),
                    row["complete"], row["created_at"],
                ],
            )
