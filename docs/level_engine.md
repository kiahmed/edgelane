# Level Engine — spec (v1)

Status: **spec — not built.** Code will live in `market/backend/level_engine/`
(its own container); this document is the design it must follow.

## 0. Why

Matrix's engine is **reactive**: every poll it re-derives a bias from the GEX
walls, net DEX, the GEX profile and call/put premium flow, picks a strategy
family from that bias, sets strikes by delta / expected move, and ranks the
candidates by `composite_score`. It has no notion of *"if price holds X it goes
to Y"* — it only changes its mind after walls, flow and premiums have already
moved.

The operator draws a set of **levels** for SPX/SPY each day (1 ATR, Golden Gate,
long / short trigger, prior-day high/low, pre-market high/low, monthly pivot,
10-min 21/200 EMA, …). Observed behaviour: when price **reclaims and holds** a
level it tends to travel to the **next** level; when it **fails** a level it
falls back to the **previous** one. The Level Engine turns that into a
deterministic, watchful decision engine that knows the map ahead of time.

## 1. Principles (non-negotiable)

1. **Deterministic.** Every decision is plain code with configured thresholds;
   same inputs → same output. No LLM in any decision path (project rule: LLMs are
   prose-only). An LLM may later (a) narrate the manager's trace, (b) translate a
   level's `condition_text` into a structured rule **once, at entry, human-approved**.
2. **Side pipeline.** Today's engine, its tiles, its evaluator, its parity tests
   and its Pub/Sub signals keep working unchanged. The Level Engine plugs in at the
   start (it consumes the backend's data) and at the end (it supplies a pick).
3. **One data puller.** Only the existing backend calls Tradier. The Level Engine
   reads the backend's cached data; it never calls Tradier itself.
4. **No UI rearrangement.** The Matrix page keeps its tiles and layout; the level
   pick fills the existing engine-pick tile when switched on.
5. **Replayable.** Every tick and every decision is persisted, so any past day can
   be re-run offline to tune rules without waiting for the market.
6. **Scope v1:** SPX 0DTE, levels entered for SPY and/or SPX, regular session
   09:30–16:00 ET. NDX / QQQ / IWM are *not* modelled — the market moves with SPX;
   mirroring onto other indices is a later, separate feature.

## 2. What exists today (reused, not rewritten)

| Need | Existing code | Use |
|---|---|---|
| Spot + 0DTE chain every `POLL_INTERVAL_SEC` (20 s) for `SYMBOLS=SPX,NDX` | `poller.poll_symbol` → `state.latest_by_symbol[sym]` (engine output incl. `bias`, `engine_pick`, `strategies`, `expected_move`, `_quote_by_symbol`) | feed source (§3.2) |
| Normalised contracts (strike, side, bid/ask/mid, greeks, OI, volume) | `poller._normalize_tradier_contract` (local `contracts` list in `poll_symbol`) | **cache it** in `PollerState.latest_contracts_by_symbol` (one line) |
| GEX/DEX/VEX/TEX by strike, walls | `dealer_exposures`, `walls.find_gex_walls_bilateral`, `bias` dict | Derivatives agent evidence |
| Call/put premium flow | `bias_engine.compute_flow_direction_score` (EdgelaneProvider payload `call_premium`/`put_premium`) | Derivatives agent evidence |
| Distance / pull to a price | `bias_engine._reach`, magnet scores | Up/Down agents ("pull toward level") |
| Premium build vs a frozen baseline | `simmer_premium_tracker` (baseline snapshot → live comparison → one verdict) | pattern for the premium-build signal (§8.2) |
| Score a structure from explicit legs | `strategy_engine.score_vertical(short, long, type_, dte)`, `score_condor(...)`, `score_butterfly(...)`, `compute_limit_premiums`, `composite_score`, `composite_verdict` | Strategy agent — **called with level-anchored contracts**, unchanged |
| Pick object the UI renders | `engine_pick` fields: strategy, name, short, spread_type, label, composite_score, composite_verdict, structure_text, net_premium, max_profit, max_loss, pop_pct, ev, ev_adjusted, health, liquidity, strikes, legs, predicted_direction | level pick uses the **same shape** (§11) |
| Projection "if spot = X at time T" | Matrix page `_buildProjectionGrid` (Black-Scholes, `market/ui/index.html`) | **port to Python** for the Risk/Reward agent (the one real port) |
| Transition-once publishing | `matrix_signals` pattern | level events (later) |
| Grading infra | `evaluator.py` (reprice legs from `_quote_by_symbol`, `EVAL_WINDOW_MIN=3`, `EVAL_ROLLING_WINDOW=20`) | untouched; level grading is separate and **event-based** (§12) |

## 3. Architecture

```
Tradier ── backend poller (only caller) ──► PollerState (spot, 0DTE chain, engine output, SPY quote)
                                │
                     GET /internal/feed/SPX  (docker network only)
                                │
                     level-engine container ── tick loop (every poll) ──► agents ──► manager
                                │                                                   │
                         Supabase (levels, ticks, evidence, beliefs, legs, day summary)
                                │                                                   │
              backend /levels/* proxy ◄──── level-engine read API (latest decision, day, history)
                                │
              Matrix page (engine-pick tile, MATRIX_DECISION_SOURCE)      Torque (later: exits, reach)
```

### 3.1 Container and listeners

New compose service `facades-levels-engine` (same image build context, own
entrypoint). It runs **two separate listeners** (two ASGI apps), so a route can
never be reached through the wrong door:

| Listener | Container bind | Published | Serves |
|---|---|---|---|
| **Read API** | `0.0.0.0:8791` | **not published** — compose network only | `GET /levels/decision/{symbol}`, `GET /levels/day/{date}`, `GET /levels/trace/{symbol}`, `GET /levels/stats/{symbol}` (recent closed legs + hit rates, for the outcomes tile) — read-only |
| **Admin** | `0.0.0.0:8790` | `127.0.0.1:8790:8790` (host loopback only) | the admin page (§10) and every write (levels add / edit / delete / import) |

Own config `facades_levels_engine.config` (§4). Database access through a least-privilege
role (§5.1), never the service_role key.

### 3.2 Data feed (no duplicate API calls)

- The backend's port 8789 is what the Cloudflare tunnel serves publicly and is
  also published on the host, so the feed route **is internet-reachable** and must
  be locked down in code:
  - `GET /internal/feed/{symbol}` requires header `X-Internal-Token`; compared with
    `hmac.compare_digest`. **Fails closed:** when `INTERNAL_FEED_TOKEN` is unset on
    the backend, the route returns 404 for every request.
  - Requests that arrived through the tunnel (`Cf-Connecting-Ip` or `Cf-Ray`
    header present) are refused (404) even with a valid token.
  - Returns only market data (no account, user or broker data).
- Payload: `ts`, `spot`, `expiration`, `dte`, `expected_move`, `contracts`
  (normalised 0DTE chain), `bias` (as computed), `engine_pick` (legacy), `spy_spot`.
- `PollerState` gains `latest_contracts_by_symbol` and `latest_spy_spot`, set in
  `poll_symbol`. SPY rides the **existing quote call** (Tradier batches symbols:
  `SPX,SPY`) — no extra request — only when `LEVEL_FEED_ENABLED=true`.
- The level engine reads the feed every `TICK_SEC` (default 20 s = the poll) and
  ignores a feed whose `ts` hasn't advanced (no double ticks).

### 3.3 Outputs

- All state is written to the `lvl_*` tables (§5).
- The read API (§3.1) serves the latest pick, a day, and the trace.
- The backend exposes `/levels/*` to Matrix as an **allow-list proxy**: exactly
  the four GETs above, forwarded to the read listener only (never the admin
  port), behind the **same auth / entitlement as `/snapshot`**. Anything else under
  `/levels/` is 404. No Cloudflare change.

### 3.4 Matrix switch (revised 2026-11-23 — "levels" means everything follows levels)

- `MATRIX_DECISION_SOURCE=engine|levels` (backend config, default `engine`).
  `engine` = today, byte-identical. `levels` = **every decision Matrix shows or
  emits comes from the level engine**; the legacy engine is kept only as a **data
  service** (GEX/DEX/walls/flow — the bias computation the level engine already
  consumes through the feed). Legacy code stays in place, inactive; it is retired
  after a few good runs.
- With `levels`:
  - **Symbols:** only SPX is polled (NDX and any other `SYMBOLS` entry are
    dropped while `levels` is on; `engine` keeps the configured list).
  - **Engine-pick tile:** the level pick. **Strategy grid:** the level candidates
    (§8.4 set) in the grid's existing shape (`strategies[strategy].best`, one card
    per strategy; the `extreme` sibling in `all_widths`). Wait / done → empty grid.
  - **Health slot** on the cards shows the R/R-based health (§8.4).
  - **Outcomes / self-eval tile, win rate, trust state** (`/accuracy/SPX`, same
    contract): from level legs (§12) via the read API's stats route.
  - **Signals / posts (`matrix_signals`), Matrix ledger, snap cards
    (`/matrix/state`, `/matrix/snap`), daily email:** follow the level pick and
    level grading (`pick_result` keyed by `pick_id`).
  - **Legacy evaluator does not grade** (no silent shadow grading); the poller
    stops capturing a gradable legacy pick. Its archive / daily-email loop keeps
    running, fed by level grading.
  - **Bias, walls, spot tiles** render as today (they are the data service).
  - The poller's cached snapshot is never mutated (the internal feed keeps
    sending the legacy output to the level engine); each consumer gets a
    level-view copy.
- **Order dialog:** places **the pick / card that is shown**, resolved from the
  level engine by `pick_id` (tile and grid); never falls back to a legacy candidate.
- No layout change.

## 4. Config — `facades_levels_engine.config` (KEY=VALUE, gitignored, `.example` committed)

| Key | Default | Meaning |
|---|---|---|
| `BACKEND_FEED_URL` | `http://edgelane-backend:8789/internal/feed` | data feed |
| `INTERNAL_FEED_TOKEN` | — | shared secret with the backend's feed route (required; empty = feed refused) |
| `SYMBOL` | `SPX` | v1 symbol |
| `TICK_SEC` | `20` | loop cadence |
| `SESSION` | `09:30-16:00` | ET, Tradier calendar respected (holidays / early close) |
| `RATIO_LOCK_TIME` | `09:35` | SPX/SPY ratio locked at this time (§6) |
| `BUFFER_PTS` | `2.5` | hysteresis band half-width around a level (SPX points) |
| `TEST_PTS` | `6.0` | approach distance: outside the band but within this = *testing* (must be > `BUFFER_PTS`) |
| `HOLD_MIN` | `10` | minutes beyond the band to count as *held* |
| `GRACE_SEC` | `60` | a re-entry into the band shorter than this doesn't reset the hold timer |
| `KNIFE_PTS` | `5.0` | one-tick move through a level larger than this = knife (must be ≥ 2×`BUFFER_PTS`) |
| `CLUSTER_PTS` | `5.0` | levels closer than this are merged into one cluster (≥ 2×`BUFFER_PTS`) |
| `CONTEST_CROSSES` | `3` | crosses within `CONTEST_WINDOW_MIN` → *contested* |
| `CONTEST_WINDOW_MIN` | `30` | |
| `DETAIL_WINDOW_MIN` | `30` | agents' zoom window (memory is the whole day) |
| `EVIDENCE_HALF_LIFE_MIN` | `15` | decay of evidence weight |
| `EVIDENCE_SCALE` | `1.0` | log-odds added per unit of evidence weight |
| `LEAN_LOGODDS` | `1.25` | log-odds the §7.2 lean adds to its scenario, **once** per (lean, level, event) (§8.5; was 0.5 re-added every tick — replay-tuned 2026-12-07) |
| `THIN_FLOOR` | `0.15` | Σ|weight| below this in a tick = thin evidence (re-pass) |
| `DECIDE_MARGIN` | `0.20` | probability lead needed to call a scenario |
| `FLIP_MARGIN` | `0.30` | probability lead needed to *change* the call |
| `MIN_DWELL_MIN` | `5` | minimum time between flips |
| `MAX_REPASS` | `2` | manager follow-up passes per tick |
| `REACH` | `both` | risk/reward computes `near` and `extreme` |
| `HIT_TOL_PTS` | `5.0` | grading (§12): a directional pick wins when spot comes within this many SPX points of its target; a range pick loses when spot gets this far outside its bounds (≈ $0.50 on SPY — SPY levels are graded in SPX space) |
| `MIN_PICK_SHOWN_MIN` | `15` | grading (§12): a pick's win / loss counts only if it was the shown pick this many minutes in all (until decided / the close), or its outcome was decided while still shown (target hit / zone exit); else not counted ("shown < 15 min") |
| `HEALTH_HYSTERESIS` | `0.05` | strategy (§8.4): a candidate keeps its R/R health band until R/R clears the band edge by this much (an R/R on 0.30 flipped thin ↔ capital trap every tick, a ±25 composite swing) |
| `PREMIUM_PULL_MIN` / `PREMIUM_IV_SCALE_PTS` / `PREMIUM_EXCESS_SCALE` / `PREMIUM_SKEW_SCALE_PTS` | `0.25` / `2.0` / `0.5` / `2.0` | premium tracker (§8.2b): pull / fade cut, and the tanh scales of IV drift, excess premium and skew drift |
| `THESIS_LOCK` / `OPEN_WAIT` | `true` / `false` | manager (§8.5): commit-and-hold to the invalidation level; OPEN_WAIT (removed 2026-12-08, off) would block the first call until a level settles |
| `INVALIDATION_PTS` | `5.0` | manager call logic only (§8.5, 2026-12-03 loss audit): a thesis breaks this far past its invalidation level — not a grading stop |
| `STATS_DAILY` | `true` | graded-leg stats restart every ET trading day (new levels, new numbers); past days stay in the DB for replay / the scorecard |
| `STATS_SINCE` | blank | graded-pick stats (win rate / regime / posts / email) count only picks from this trade date on — a clean record after a rules change |
| `BIAS_HYSTERESIS` | `5.0` | combined bias (§8.5): score points past a band edge before the chip label changes |
| `REPLAY_KEEP_DAYS` | `10` | retention (§13): trading days of `lvl_ticks` kept for replay / the scorecard |
| `PICK_SWITCH_MARGIN` | `5.0` | strategy (§8.4): composite points a challenger must beat the current pick by to replace it (stops near-tied picks swapping every tick) |
| `LVL_DB_URL` | — | Postgres DSN of the `facades_levels_engine_rw` role (§5.1) — **not** the service_role key |
| `LVL_REPLAY_DB_URL` | — | DSN of the `facades_levels_engine_replay` role (§14) |
| `READ_PORT` / `ADMIN_PORT` | `8791` / `8790` | listeners (§3.1) |

## 5. Data model (Supabase, new tables, prefix `lvl_`)

| Table | Key columns | Notes |
|---|---|---|
| `lvl_levels` | `id`, `trade_date`, `symbol` (SPY\|SPX), `price` (nullable for SPX), `name`, `kind` (optional: support/resistance/pivot/trigger), `condition_text` (free text, unused v1), `condition_rule` (jsonb, null v1), `source` (`entered`\|`converted`), `created_at`, `updated_at` | editable only while `trade_date = today` (enforced server-side) |
| `lvl_level_audit` | `level_id`, `action`, `before`, `after`, `at` | every add / edit / delete |
| `lvl_ticks` | `trade_date`, `ts`, `spx`, `spy`, `ratio`, `zone`, `chain` (jsonb: every 0DTE contract with strike inside [lowest level − 2 EM, highest level + 2 EM] — strike, side, bid, ask, mid, last, delta, gamma, theta, vega, iv, OI, volume), `bias` (jsonb, the feed's) | ~1,200 rows/day; the replay source — enough for the strategy and R/R agents to be reproduced exactly |
| `lvl_level_state` | `trade_date`, `level_id`, `ts`, `state`, `since`, `crosses`, `last_held_side` | per-level state machine (§7), one row per transition |
| `lvl_evidence` | `trade_date`, `ts`, `agent`, `scenario` (up\|down\|range), `weight` (−1…+1), `kind`, `detail` (jsonb), `reason` (text) | the shared board |
| `lvl_beliefs` | `trade_date`, `ts`, `p_up`, `p_down`, `p_range`, `call`, `target_level_id`, `invalidation_level_id`, `confidence`, `trace` (text) | one row per tick |
| `lvl_picks` | `trade_date`, `ts`, `pick` (jsonb, `engine_pick` shape + level fields) | on change only |
| `lvl_legs` | `id` (`{trade_date}:p{pick_id}`), `trade_date`, `opened_at`, `call`, `target_level_id`, `invalidation_level_id`, `entry_spot`, `exit_spot`, `target_level` / `invalidation_level` (jsonb {price,name}, fixed at open), `pick` (jsonb), `closed_at`, `result` (win\|loss\|void — §12; old flipped\|unresolved rows tolerated), `close_reason` (target\|session_close\|zone_exit\|zone_held; old invalidation\|flipped rows tolerated), `ungraded_reason` (void: short\|at_target\|outside_zone\|no_levels), `shown_min`, `last_shown_at`, `progress_pct`, `mae_pts`, `time_to_target_min`, `strategy_pnl` | grading (§12) — one row per pick shown |
| `lvl_day_summary` | `trade_date`, `close`, `final_zone`, `levels_outcome` (jsonb: per level held/failed/broken/contested/untested), `legs` (counts), `notes` | end of day (§13), read-only after close |

### 5.1 Database roles (least privilege)

- `facades_levels_engine_rw`: LOGIN, no superuser / bypassrls; `select, insert, update,
  delete` on `lvl_*` only (and `usage` on the schema). Its DSN is the only
  credential the container gets. It has no access to any other table — notably
  not broker or user data. (Same pattern as the poster `poster_dedupe_rw` role.)
- `facades_levels_engine_replay`: `select` on the live `lvl_*` tables, all privileges on
  schema `lvl_replay` only. It **cannot write live tables**, by grant (§14).
- RLS on every `lvl_*` table with policies for these roles only; no anon /
  authenticated grants (Matrix reads via the backend proxy, not PostgREST).
- The admin page and past-date read-only rule are enforced in the level engine
  **and** by a trigger refusing writes to `lvl_levels` where `trade_date < current_date`
  (ET).

## 6. Levels: entry and SPY→SPX conversion

- The operator enters levels for **SPY and/or SPX**. SPX levels entered directly
  (e.g. the day's highest / lowest boundaries) are used as-is.
- Missing SPX levels are **converted**: `spx_level = spy_level × ratio`.
  - Before 09:35: `ratio = prior close SPX / prior close SPY` (provisional).
  - At `RATIO_LOCK_TIME` (09:35): `ratio = live SPX / live SPY`, **locked for the
    day** so level prices — and the strikes built on them — never drift.
  - Converted rows are stored with `source=converted` and the ratio used.
- If an SPY level and an entered SPX level convert to within `BUFFER_PTS` of each
  other, they are merged (the entered SPX price wins; both names kept).
- Strikes: each level maps to the **nearest listed SPX strike** (5-pt grid).

## 7. The level state machine (deterministic core)

### 7.0 Clusters

Levels (after SPY→SPX conversion) closer than `CLUSTER_PTS` are merged into one
**cluster**: price = mean, names joined, strongest `kind` kept. The state machine
runs on clusters, so bands never overlap. Below, "level" means cluster.

### 7.1 Per-level state

For level `L`, each tick computes the signed distance `d = spot − L` and
`side(d) = +1 if d > BUFFER_PTS, −1 if d < −BUFFER_PTS, 0 otherwise` (inside the
band; `spot == L` is `d = 0`, side 0).

States (directional ones carry `up` = crossed from below, `down` = from above):

| State | Meaning |
|---|---|
| `away_above` / `away_below` | `|d| > TEST_PTS`, no active event |
| `testing` | `BUFFER_PTS < |d| ≤ TEST_PTS` or side 0, coming from `away_*`, no active event |
| `crossed_up` / `crossed_down` | side flipped to ±1 from the other side (or from the band, entered from the other side); hold timer running |
| `held_up` / `held_down` | side stayed ±1 for `HOLD_MIN` (timer, see below) |
| `failed_up` / `failed_down` | from `crossed_*` before `held_*`: side went back to the origin side (−1 for `up`) |
| `broken_up` / `broken_down` | a held level lost on the other side (rule 6), or a knife (rule 2) |
| `contested` | `CONTEST_CROSSES` crosses within `CONTEST_WINDOW_MIN` |

Transition rules, applied **in this order** each tick (first match wins):

1. **Contested.** A *cross* is one change of `side(d)` from −1 to +1 or +1 to −1
   (passing through 0 doesn't count on its own). If the level's crosses within
   the last `CONTEST_WINDOW_MIN` ≥ `CONTEST_CROSSES` → `contested`. It leaves
   `contested` only when side stays ±1 for `HOLD_MIN` → `held_up` / `held_down`.
2. **Knife.** If in one tick spot moved through `L` from one side to the other by
   more than `KNIFE_PTS` (|Δspot| > `KNIFE_PTS` and the sign of `d` changed) →
   `broken_down` (downward) / `broken_up` (upward), from **any** non-contested state.
3. **Cross.** Side changes to +1 from −1 (or from 0 after last being −1) →
   `crossed_up`; to −1 from +1 → `crossed_down`. Starts the hold timer.
4. **Hold timer.** While `crossed_*`: the timer runs while side stays on the
   crossed side. If side returns to **0** (band) the timer **pauses**; a stay in the
   band longer than `GRACE_SEC` **resets** it to zero. Side going to the origin
   side → `failed_*` (rule 5). Timer ≥ `HOLD_MIN` → `held_*`.
5. **Fail.** From `crossed_up`: side becomes −1 → `failed_up` (price failed to hold
   above and is back below). Mirror for `crossed_down` → `failed_down`.
6. **Break of a held level.** Each level keeps a `last_held_side` memory (+1 after
   `held_up`, −1 after `held_down`; cleared only by a knife or the end of day),
   because rule 3 overwrites the state with `crossed_*` before `held_*` is reached
   again. With `last_held_side = +1` (support from above): a new `crossed_down`
   that then reaches `held_down` → `broken_down` (lost support).
   Mirror: from `held_down` a `crossed_up` reaching `held_up` → `broken_up`
   (resistance taken). A knife (rule 2) breaks it immediately.
7. **Settle.** `failed_*`, `broken_*` and `held_*` decay back to `away_*` /
   `testing` only after `|d| > TEST_PTS` for `HOLD_MIN` with no new cross —
   so the event stays visible to the agents for the rest of its relevance.
8. Otherwise: `away_above` / `away_below` / `testing` from `d`.

**Zone** = the nearest level below spot (`lower`) and above (`upper`). Above the
highest → `above_all`; below the lowest → `below_all`. A level whose band
contains spot counts as **both** the zone's `lower` and `upper` for that tick.

### 7.2 Scenario mapping (complete)

`T_up` = the next level above the reference level; `T_down` = the next below.
Up-side events are mirrored exactly for down-side events.

| Event (on the level named) | Up target | Down target | Lean |
|---|---|---|---|
| no events in the zone | `upper` | `lower` | none |
| `upper` → `crossed_up` | next above `upper` | `upper` | up (pending hold) |
| `upper` → `held_up` | next above `upper` | `upper` | **up** |
| `upper` → `failed_up` | `upper` | `lower` | **down** |
| `upper` → `broken_up` (knife or taken resistance) | next above `upper` | `upper` | **up** |
| `lower` → `crossed_down` | `lower` | next below `lower` | down (pending hold) |
| `lower` → `held_down` | `lower` | next below `lower` | **down** |
| `lower` → `failed_down` | `upper` | `lower` | **up** |
| `lower` → `broken_down` (knife or lost support) | `lower` | next below `lower` | **down** |
| any bracketing level `contested` | `upper` | `lower` | **range** between them |
| `below_all` (revised 2026-12-07) | the lowest level (the way back) | — (the manager's day low beyond the map) | none → **up** once price turns `INVALIDATION_PTS` off the low |
| `above_all` (revised 2026-12-07) | — (the manager's day high beyond the map) | the highest level (the way back) | none → **down** once price turns `INVALIDATION_PTS` off the high |

**Outside the map (`OUTSIDE_MAP_BACK`, default on; revised 2026-12-07).** v1 said
`done` — no call until price came back. Now the target is the way **back** to the
last level crossed, because price often returns to it. The invalidation is a
synthetic level: the day's extreme beyond the map (tracked by the manager); a
fresh extreme by `INVALIDATION_PTS` past it ends the thesis. No lean is invented
on the way out; once price has turned back by `INVALIDATION_PTS` off that
extreme, the scenario leans back toward the map (counted once, like a level
lean). Every other mechanism runs as inside the map — the premium tracker on the
level's strikes, the watchers (progress measured from the extreme), the thesis
lock, picks and grading; the back direction is exempt from the structure gate
(no level event out there) and from `TIGHT_BOX_PTS` (level ↔ extreme is not a
two-level box). `OUTSIDE_MAP_BACK=false` restores v1's `done`.

**Both bracketing levels have events:** the **most recent** event sets the lean;
`contested` on either always wins (range). Ties within one tick: the larger |d|
move wins.

## 8. Agents and the shared board

Agents are **plain functions**, not processes. Each tick, one loop runs them in a
fixed order; each reads the board (this tick's earlier posts + the persisted day
memory) and posts evidence. That ordering guarantees one agent's output is the
next agent's input.

```
tick → [1] state machine → [2] derivatives → [3] up watcher, [4] down watcher
     → [5] risk/reward → [6] strategy → [7] manager (may re-pass 2–6, ≤ MAX_REPASS)
```

Evidence: `{agent, scenario, weight ∈ [−1,1], kind, detail, reason}`.

### 8.1 Derivatives agent (reuses today's engine output)

Reads the feed's `bias` dict (walls, net GEX/DEX, flow premiums, magnet). Posts:
- `wall_pull`: put/call wall between spot and a target → support / resistance for
  that scenario (weight from wall strength × reach).
- `dex_skew`: net DEX sign → small weight toward up/down.
- `flow`: call vs put premium share → weight toward up/down.
It **does not decide**; up/down watchers read its posts and confirm or discount
them against price action.

### 8.2 Up watcher and Down watcher (mirror images)

For their side's target level `T` (from §7.2):
- `progress`: distance covered toward `T` since the zone was entered, and pace
  (points per minute over `DETAIL_WINDOW_MIN`, `_reach`-style scaling).
- `hold`: the hold timer of the level just crossed toward `T`.
- (premium: moved to the per-strike premium tracker, §8.2b — the old
  `premium_build` compared one strike's raw mid to a frozen baseline, which
  moves with price and time, not demand.)
- `retouch`: price returned to the level it came from → negative for its side.
- `derivatives_agreement`: does the derivatives agent's evidence point the same
  way while price confirms? Agreement amplifies; disagreement without price
  confirmation is discounted.

### 8.2b Per-strike premium tracker (revised 2026-12, `brain/premium.py`)

Is a level's strike **pulling** (being bought) or **fading** (being sold)? Per
tick, from the tick's own `lvl_ticks.chain` (no new table, no extra Tradier
call), for every contract in the level window:
- **IV drift:** IV now − its first IV of the session (rising = bid / pull).
- **Excess premium:** Σ vega · ΔIV · 100 — the part of the move that isn't price
  (delta) or time (theta).
- **Signed volume:** new volume since the last tick, split buy / sell by where
  the last print sits in the bid–ask.

One blended score per strike in [−1, 1] (half session-cumulative, half
recency-weighted with `EVIDENCE_HALF_LIFE_MIN`; no 5/15/30 windows):
`0.35·tanh(ΔIV/PREMIUM_IV_SCALE_PTS) + 0.35·flow + 0.30·tanh(excess/(PREMIUM_EXCESS_SCALE·mid))`.
Per level: calls for a level above spot, puts below; `≥ PREMIUM_PULL_MIN` pull,
`≤ −` fade. **Skew:** put IV − call IV at ± half the expected move, and its
drift since the open (rising put skew = bearish).
Evidence (every pass): `strike_pull` (up / down: `premium_max · score` of the
target's strike; a fade is negative) and `skew_drift`. Memory is fixed-size per
contract; a restart rebuilds it by replaying today's ticks (warm start), so does
replay. The decision carries `premium` (per-level pull / fade + skew).

### 8.3 Risk / Reward agent

For the strategy agent's candidates, and for each reach (`near` = next levels,
`extreme` = the day's highest / lowest levels):
- `cost_now` (debit), `value_at_target` (Black-Scholes projection of the legs at
  spot = target level, at the projected time — ported from the Matrix Lookup grid),
  `payoff_multiple = value_at_target / cost_now`, distance in expected moves.
Posts `rr` evidence (doesn't move direction beliefs; informs the pick).

### 8.4 Strategy agent

- Candidate set (**level engine only**): long call, long put, bull call, bear put,
  call fly, put fly, **straddle**, **strangle**, iron condor (range days only).
  No credit verticals (bull put / bear call) — today's engine keeps them.
- Strikes come **from levels** (nearest listed strike), fixed for the day:
  - up: long at the nearest strike that is **not in the money** (lowest strike ≥
    spot), short at `T_up`; fly centred on `T_up`. Revised 2026-11-24 — the
    nearest-to-spot rule could buy an ITM leg, which overprices the debit.
  - down: mirror (long put = highest strike ≤ spot).
  - straddle: at the nearest level to spot. Strangle: call at next-up level, put at
    next-down level (`near`); `extreme` variant at the day's highest/lowest.
  - condor: wings at the contested zone's two levels.
- Scoring: existing `score_vertical` / `score_butterfly` / `score_condor` with these
  contracts, `compute_limit_premiums`, `composite_score`, `composite_verdict` —
  **unchanged**. New: a small `score_straddle_strangle` producing the same fields
  (net debit, breakevens, max loss = debit, EV, POP) so `composite_score` works.
- Strikes are **rebuilt only** when every level on one side has been passed
  (targets achieved), the day's levels are edited, or a directional long leg
  has gone in the money (re-struck OTM; strikes only move in the call's
  direction, so they can't flip-flop).
- **Pick stickiness:** the current pick stays unless a challenger beats its
  composite by `PICK_SWITCH_MARGIN` (5) points.
- **Health = R/R to the level** (revised 2026-11-23). The legacy health rule
  marks every debit at DTE ≤ 2 `broken` and measures max profit at expiry over the
  full width, so it never fits a 0DTE level trade. Level picks set
  `health` from `rr_profit = (value_at_target − cost) / cost` (§8.3, near reach):
  `≥ 0.60` healthy, `0.30–0.60` thin, `< 0.30` capital_trap (the legacy debit
  bands, applied to the level target); no DTE veto. Set before `composite_score`
  (so the badge ranks on it); the scorer's own value is kept as `health_legacy`.
  The card shows R/R in the health slot. Limit-premium tiers unchanged.

### 8.5 Manager (orchestrator)

Who posts `range` evidence: the state machine (`contested` → +0.6), both watchers
when pace toward **both** targets is below a floor (`stall` → +0.3), and the
derivatives agent when spot is pinned at a strong positive-gamma wall inside the
zone (`pin` → +0.3).

Belief update, per tick, per scenario `s ∈ {up, down, range}` in log-odds `ℓ_s`:

1. **Decay:** `ℓ_s ← λ · ℓ_s`, with `λ = 0.5 ^ (TICK_SEC / (EVIDENCE_HALF_LIFE_MIN·60))`.
2. **Lean:** the §7.2 lean adds `LEAN_LOGODDS` to its scenario (none → no add) —
   **once** per lean identity (lean scenario, reference level, reference event),
   see "Lean counted once" below.
3. **Evidence:** `ℓ_s += EVIDENCE_SCALE · Σ w` over this tick's evidence for `s`
   (each `w ∈ [−1, 1]`).
4. **Probabilities:** `p = softmax(ℓ)`.

- **Count once (de-dup, revised 2026-12-07):** step 3 adds each post's *new* part.
  An evidence identity — (agent, kind, scenario) plus its detail key (wall
  strike, level, strike, hold state) — adds its weight once while it persists;
  a re-post with the same sign and |Δw| ≤ `EVIDENCE_DEDUP_EPS` (0.05) adds
  nothing (the earlier contribution decays via λ), a larger change or a sign
  flip adds only Δw, and an identity no longer posted is forgotten (it counts
  again if it returns). Re-passes add only identities not yet counted, and
  "thin" is judged on the new parts (a scenario with a lean is never thin for the
  decision — the lean is standing structure, still in ℓ). Re-posting every tick made a
  static 0.15 signal saturate at w/(1−λ) ≈ 10 log-odds (p ≈ 1.0 on a wait).
  Every post is still stored; `detail.counted` / `weight_applied` show what moved
  ℓ and the trace's drivers are the applied contributions.
- **Lean counted once (revised 2026-12-07):** the lean goes through the same
  ledger, keyed (lean scenario, reference level, reference event) with value
  `LEAN_LOGODDS`: a new lean adds it once, an unchanged lean adds nothing (it
  decays with λ like any evidence), a lean on a different scenario / level /
  event (`crossed_up` → `held_up` included) adds once more. Re-added every tick
  it saturated ℓ at `LEAN/(1−λ)` ≈ 33 log-odds: every call read confidence
  ≈ 1.00 (the bias chip's levels vote always at full weight), and after a thesis
  broke the new direction needed ~15–20 min to out-wait the piled-up old lean.
  The lean row carries `detail.counted` / `logodds_applied` / `ledger_ref`.
- **Lean superseded / falsified (2026-12-07):** the lean is one standing read of
  the level map, not an independent fact. A lean on a *different scenario*
  withdraws what earlier leans left in ℓ (their decayed contribution), and when
  a thesis's frozen invalidation breaks (`THESIS_LOCK`) the broken call's lean
  is withdrawn — price contradicted it. A lean going to none / done just decays
  and stays the standing read, so a lean flickering off and back (range → done
  → range at the map's edge) is not re-added.
  Other evidence is untouched. Without this a new lean, added once, sat under
  the residue of the old crossed + held leans for about a half-life.
  `belief.logodds` carries `lean_retracted`, `lean_contrib` and `lean_ref`
  (restart rebuilds the lean's share and the standing lean from them).

Decision (margins are on **probabilities**):
- Call the top scenario when `p_top − p_second ≥ DECIDE_MARGIN`; else `wait`.
- To **change** an existing call: `p_new − p_current ≥ FLIP_MARGIN` **and**
  `MIN_DWELL_MIN` since the last change.
- **Thin evidence:** `Σ|w| < THIN_FLOOR` this tick → re-run the derivatives and
  watcher agents over `2 × DETAIL_WINDOW_MIN` and re-apply step 3, at most
  `MAX_REPASS` times; still thin → keep the current call.
- Outside the map: the way back to the last level (§7.2); `done` only with
  `OUTSIDE_MAP_BACK=false`.

Output per tick: call (up / down / range / wait / done), target and invalidation
levels (from §7.2), confidence (`p` of the call; null on wait / done, with `reason`
saying why there is no call — "between pml 7,231 and yLOD 7,267 — no level tested
yet"), the pick, and a plain-English **trace**
listing the evidence that moved `ℓ` most, in order.

**Commit, don't flip (revised 2026-12, `THESIS_LOCK` / `OPEN_WAIT`).** The goal
is to pick up where the day is heading and hold it:
- **Open wait — removed 2026-12-08 (`OPEN_WAIT=false`, the default):** it
  blocked the day's first call until a level settled (a 10-min hold), so on a
  clean trend through closely spaced levels the engine sat out the whole move
  (2026-12-08: 35 pts down, no call). The engine decides from whatever levels
  exist at any moment.
- **Always a call (`ALWAYS_CALL`, default on; 2026-12-08, owner):** levels are
  hypotheses, not a direction. The engine always shows its best read of where
  price goes next — the most probable scenario that has its levels (up / down to
  the next level, or range), however slim the lead (status `best_guess` when the
  lead is under `DECIDE_MARGIN`). When a thesis breaks it moves straight to the
  next best call. It waits only when no scenario has levels. The gates below
  (structure, decide margin from wait) apply only with `ALWAYS_CALL=false`.
- **Best guesses stay fluid (2026-12-08, from the scenario matrix):** only a
  decisive call (lead ≥ `DECIDE_MARGIN`) is locked; a `best_guess` is re-read
  from the evidence every tick, and holds unless another read beats it by
  `GUESS_MARGIN` (0.05) — no flicker. Near-ties go to **range** ("no
  direction"), never to "up" by list order. A level turning **contested**
  releases a directional lock (chop is not a held reclaim). Outside the map the
  way back is called only after the turn (lean back); until then the status is
  `watching_back`.
- **No forced trade (`NO_TRADE_ON_SKIP`, default on; 2026-12-08, owner):** the
  call always shows, but when its best structure's own verdict is "do not
  trade" there is **no pick** — the decision carries `no_trade` {strategy,
  composite, verdict}, the tile says "no trade worth taking — best was …", the
  grid still shows what was considered, and nothing is graded.
- **Live support / resistance (2026-12-08):** a level held above for `HOLD_MIN`
  becomes `support`, held below becomes `resistance` — written to the day's
  `lvl_levels` rows (audited; the admin page shows it). Labels only: no decision
  reads `kind`, and a kind-only change never counts as "levels changed" (no
  re-strike, the level's state is kept).
- **Structure:** from `wait`, a directional call also needs the scenario's lean
  on its side (a reclaim / loss), so a broken thesis isn't re-entered on
  leftover probability.
- **Thesis lock:** a directional call freezes its invalidation level; while it
  stands, that level only ratchets in the call's direction (a reclaimed level
  becomes the new floor), so a target hit rolls the call to the **next level**
  with a tighter invalidation. The call changes only when spot breaks the
  frozen invalidation by `BUFFER_PTS` — to a decisive new call, else `wait`. A
  range call is NOT locked (revised 2026-12-08): it is "no direction", so clear
  directional evidence ends it through the normal flip rules, and its bounds
  follow the live scenario (never frozen) so its structure is struck at the
  current levels. Strikes are frozen per call AND its levels (§8.4).
- The probability / dwell rules above still run underneath (and alone with
  `THESIS_LOCK=false`).

**Combined bias (`brain/bias.py`)** — what Matrix's bias chip shows in levels
mode, replacing the walls-only 0DTE score (±45, flipped on every wall cross).
Weighted votes in [−1, 1]: levels call × confidence 0.35, premium pull of the
targets 0.25, put-skew drift 0.10, price vs its session TWAP + 30-min drift
0.15, net DEX 0.05, put-wall magnet 0.10 (zero inside a `BUFFER_PTS` dead band,
so a wall cross can't flip it). Net GEX scales conviction (negative ×1.15,
positive ×0.85). Legacy bands with `BIAS_HYSTERESIS`; confidence high when
|score| ≥ 50 and the levels call agrees. The decision carries `bias`.

## 9. Situations the spec must handle (acceptance cases)

| Case | Expected |
|---|---|
| Opens inside a zone, drifts | `wait` / range lean; no pick until evidence |
| Reclaims `upper`, holds 10 min, premium at next-up building | **up**, target next-up, invalidation `upper` |
| Crosses `upper`, falls back within 10 min | `upper` → `failed_up`; lean **down** to `lower` |
| Knifes through `lower` (> `KNIFE_PTS` in one tick) | `broken_down`; **down** to next below |
| Zigzags across one level 3× in 30 min | `contested`; **range** (condor/fly between neighbours) |
| Two levels 3 pts apart | merged into one cluster (§7.0) |
| Wick back into the band for 30 s while `crossed_up` | timer pauses, not reset (`GRACE_SEC`) |
| Derivatives say up, price flat | discounted; no call change |
| Up call open, put premium builds and price retouches origin | down evidence accumulates; flip only past `FLIP_MARGIN` + dwell |
| Passes the highest level | wait, then **down** back to it once price turns `INVALIDATION_PTS` off the high; a fresh high past it ends that call (`done` only with `OUTSIDE_MAP_BACK=false`) |
| Levels edited mid-session | re-read next tick; strikes rebuilt; audit row |
| Feed stale (ts not advancing) | no tick, no decision; status shows stale |

## 10. Admin page — "Level Engine Management"

Single server-rendered HTML page on the level engine's **admin listener** (§3.1:
container `0.0.0.0:8790`, published to the host as `127.0.0.1:8790` only; never
proxied, never on the tunnel).
- **Today:** table of levels (symbol, price, name, kind, condition text, source);
  add, edit, delete; **bulk paste** (`SPY 595.20 PM high` per line); converted SPX
  values shown once the ratio is set.
- **Past dates:** date picker → levels, each level's outcome, legs and the day
  summary, **read-only** (server refuses writes for `trade_date < today`).
- Every write → `lvl_level_audit`.
- Make targets (backup / automation): `make levels-show DATE=…`,
  `make levels-import FILE=levels.csv`.

## 11. Pick contract (what Matrix renders)

Same keys as `engine_pick` (§2), plus:
`source: "levels"`, `pick_id` (for the order dialog, §3.4), `call` (up/down/range/wait/done), `target_level` {price, name},
`invalidation_level` {price, name}, `confidence`, `reason` (one line from the trace),
`rr` {near: {cost, value, multiple, target}, extreme: {…}}.
The tile shows one compact line for `rr`:
`Near: risk $310 → +$900 at 7,280 · Extreme: risk $85 → +$1,400 at 7,320`.

## 12. Grading (the true outcome of every pick — revised 2026-12-07)

- **One entry per pick:** every distinct `pick_id` the manager shows on a call
  (up / down / range) is one graded entry, opened the first time it is shown
  (levels fixed then); shown again later = the same entry. No pick → nothing graded.
- **Held to the close, on its own:** later picks, call changes, flips and the
  thesis lock / ratchet never close it (they move the *call*, not the grade).
  - Directional: `win` (`target`) as soon as spot comes within `HIT_TOL_PTS`
    of its target; else `loss` (`session_close`) at the close.
  - Range: `loss` (`zone_exit`) as soon as spot leaves
    `[lower − HIT_TOL_PTS, upper + HIT_TOL_PTS]`; else `win` (`zone_held`) at the close.
- **Only picks that lasted count (symmetric):** the win / loss counts if the
  pick was the shown pick for ≥ `MIN_PICK_SHOWN_MIN` in total (shown time up to
  when its outcome is decided, or the close), or its outcome was decided while
  it was still shown — a directional target hit (win) or a range zone exit
  (loss). Otherwise the entry is `void`, `ungraded_reason` `short` ("shown <
  15 min"): kept, out of every stat.
- **No free wins:** a directional pick whose target is already within
  `HIT_TOL_PTS` of spot when first shown (`at_target`), or a range pick with
  spot already outside its widened bounds (`outside_zone`), is `void` at once.
- Recorded (informational): exit spot, time to target, max adverse excursion,
  progress %, strategy P&L (repriced from the feed's contracts).
- Win rate = wins / (wins + losses), per call type and **per target level
  name**; `STATS_SINCE` cuts the history. Served by `GET /levels/stats/{symbol}`
  (contract C3, `void` rows excluded) for Matrix's outcomes tile.
- With `MATRIX_DECISION_SOURCE=levels` the legacy evaluator does not grade (§3.4).

## 13. End of day

At session close: `lvl_day_summary` — close, final zone, each level's outcome
(held as support / resistance, failed, broken, contested, untested), pick-entry
counts (win / loss, plus `not_counted` by reason),
`coverage` (ticks, first / last, longest gap — the 4:15 email reads it) and
`premium` (final per-level pull / fade, put skew + drift, ATM IV, net signed
call / put volume; migration 0039). Read-only afterwards. (Using it to seed the
next day is a later feature.)

**Self-cleaning (`retention.py`, no cron):** right after the summary is
written, and once on boot for any missed day, the engine deletes earlier days'
`lvl_evidence` / `lvl_beliefs` / `lvl_level_state` (today is kept for restarts)
and `lvl_ticks` older than the newest `REPLAY_KEEP_DAYS` trading days (the
replay / scorecard source). Picks, legs and summaries are kept (small).
`make db-prune ENGINE=levels` applies the same policy on demand.

**Single writer:** the tick loop holds a Postgres advisory lock (session-mode
pooler); a second replica stays standby and takes over if the writer goes away.

## 14. Replay harness

`make levels-replay DATE=YYYY-MM-DD [CONFIG=…]` re-runs the whole pipeline over
that day's `lvl_ticks` (spot, ratio, the stored `chain` and `bias`) and that day's
levels with a given config. It connects as `facades_levels_engine_replay`, which can only
**read** live `lvl_*` tables and **write** schema `lvl_replay` (§5.1) — so a replay
can't touch live data by construction, not just by a parameter. It prints the
legs and results and can diff two configs. Because ticks carry the chain, the
strategy and R/R agents replay exactly. Built in phase 1, before any decision logic.

**Scorecard:** `make levels-scorecard [DAYS=10]` replays the last N recorded days
through the current code into memory (writes nothing) and grades alignment:
per call, target before invalidation; per day, the realized direction and its
destination level, how long until the first directional call, the share of
time on the right side, flips, and whether a leg aimed at the destination.
Offline only — never an input to a live decision. `CHECK=1` also runs
`level_engine/coherence.py` on every tick of every recorded day: a call while
levels exist; the pick's family matches the call; strikes at the call's
CURRENT levels (range: condor shorts at the bounds, fly body inside them); no
ITM long leg; no do-not-trade pick; target ahead of spot. The same checks run
on the synthetic scenario matrix (tests/level_engine/test_scenario_matrix.py:
trends, stalls, reverts, breakouts, chop, knife, outside the map, premium
against price, moving ranges) on production settings.

## 15. Torque (later phase)

- Reads `lvl_levels` (today) and the latest decision.
- Strike auto-fill snaps to level strikes; a **reach** selector (`Next level` /
  `Extreme`) on strangle / long call / long put.
- TP at the target level, SL at the invalidation level; the guardian exits when
  price reaches them (reusing its re-pricing / exit machinery).

## 16. Phases

1. **Foundation:** tables, admin page + make targets, SPY→SPX conversion, backend
   feed endpoint, level-engine container with tick recording, state machine,
   replay harness. *No picks yet.* Matrix shows nothing new.
2. **Brain:** agents + manager + traces; decisions recorded and graded in shadow;
   read API; `/levels/*` proxy.
3. **Matrix:** strategy agent (incl. straddle/strangle scorer), Risk/Reward
   (projection port), `MATRIX_DECISION_SOURCE=levels`, the tile line.
4. **Torque:** level-based exits and reach.
5. **Later:** `condition_text` → `condition_rule` (LLM at entry, approved),
   overshoot / retest agent, next-day use of the day summary, NDX mirror,
   Reflex/Simmer consumers.

## 17. Risks and guards

- **Bad levels** (typo): soft typo check, no hard guard (the ±5% guard was removed 2026-11-23 — it rejected valid levels after big days). A new or edited level more than ±`TYPO_CHECK_PCT` % (default 30; 0 = off) from the latest SPY / SPX trade is not saved until confirmed: the admin page shows e.g. "SPY 72.48 is 90% below the last trade 722.29 — typo?" with a one-click **Save anyway**; the JSON API answers 409 `needs_confirm` (resend with `"confirm": true`; bulk `dry_run` lists the flags); `levels_cli import` exits 1 unless `--force`. Unknown last trade → no check. The page also shows the latest trade next to the table.
- **Feed outage:** no tick, no decision; status `stale`; legs stay open.
- **Ratio drift:** locked at 09:35 by design.
- **Thresholds untested:** every default (`BUFFER_PTS`, `KNIFE_PTS`, `HOLD_MIN`,
  margins) is a starting point. `KNIFE_PTS=5` in particular can fire on an
  ordinary 20 s SPX move — tune all of them in replay (§14) before going live.
- **Over-trading:** flip margin + dwell + `wait` default.
- **Exposure:** the feed is token-guarded, fail-closed and refuses tunnel traffic;
  the proxy is a three-GET allow-list behind Matrix auth; admin + writes live on a
  separate loopback-only listener; the DB role sees `lvl_*` only.
- **Regression:** legacy engine, evaluator, parity tests and signals untouched;
  the backend changes are the cached contracts / SPY quote, the feed endpoint,
  the `/levels/*` allow-list proxy, the response-only pick swap and the order
  dialog's level-pick lookup — all behind `LEVEL_FEED_ENABLED` /
  `MATRIX_DECISION_SOURCE`.
