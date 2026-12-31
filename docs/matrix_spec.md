# Matrix — spec

**The one spec for Matrix** (`matrix.facades.trade`, `market/ui/index.html` + the
FastAPI backend), including the **Level Engine** that drives it in levels mode. How
to use it: **`docs/matrix_operating_manual.html`**. Shared backend pieces (auth,
contact tickets, the Tradier integration) are in **`docs/backend_platform_spec.md`**;
Torque is in **`docs/torque_spec.md`**.

| Part | What | Status |
|---|---|---|
| I | Level Engine — levels, state machine, agents, manager, grading, replay (§0–§17) | **BUILT** — live, levels mode |
| II | Spread-outcome evaluation + bias trust state (engine mode self-eval) | **BUILT** |
| III | Debit smart strike picker + per-ticker strike profiles, and their admin page | **BUILT** |
| IV | Matrix → Postiz: events, read-only API, snapshot rendering | **BUILT** (shipped 2026-09) |
| V | Butterfly breakeven + profit-taking (notes) | **PLANNED** |

Section numbers inside each Part are the original ones, so a reference such as
"Level Engine §3.2" means Part I §3.2.

Merged 2026-12-20 from: `level_engine.md`, `spread_outcome_eval.md`, `strike_profiles.md`,
`strike_profiles_admin_ui.md`, `matrix_events_update.md`, `be_and_tp_butteryflys.md`
(removed; history in git).

Status legend: **BUILT** = shipped & tested · **PLANNED** = specced, not built.

---

## Part I — Level Engine (v1)

Status: **BUILT** — live in `market/backend/level_engine/` (its own container,
`facades-levels-engine`); this is the design it follows.

### 0. Why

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

### 1. Principles (non-negotiable)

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

### 2. What exists today (reused, not rewritten)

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

### 3. Architecture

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

#### 3.1 Container and listeners

New compose service `facades-levels-engine` (same image build context, own
entrypoint). It runs **two separate listeners** (two ASGI apps), so a route can
never be reached through the wrong door:

| Listener | Container bind | Published | Serves |
|---|---|---|---|
| **Read API** | `0.0.0.0:8791` | **not published** — compose network only | `GET /levels/decision/{symbol}`, `GET /levels/day/{date}`, `GET /levels/trace/{symbol}`, `GET /levels/stats/{symbol}` (recent closed legs + hit rates, for the outcomes tile) — read-only |
| **Admin** | `0.0.0.0:8790` | `127.0.0.1:8790:8790` (host loopback only) | the admin page (§10) and every write (levels add / edit / delete / import) |

Own config `facades_levels_engine.config` (§4). Database access through a least-privilege
role (§5.1), never the service_role key.

#### 3.2 Data feed (no duplicate API calls)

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
- The level engine asks for the feed about every 5 s and ignores a feed whose `ts`
  hasn't advanced (no double ticks), so ticks follow the backend's poll. Off-hours,
  while the backend has no snapshot, it asks once a minute.
- **Fresh or nothing (2026-12-25):** while the market is open, a snapshot whose own
  `ts` is older than 120 s (`SNAPSHOT_MAX_AGE_SEC`) or unreadable is answered
  `503 {"error": "no snapshot yet"}`, so an engine started mid-session waits for a
  fresh poll instead of acting on old prices. With the market closed the last
  session's snapshot is still served.
- These requests are also how the backend knows the engine is running (§3.5).

#### 3.3 Outputs

- All state is written to the `lvl_*` tables (§5).
- The read API (§3.1) serves the latest pick, a day, and the trace.
- The backend exposes `/levels/*` to Matrix as an **allow-list proxy**: exactly
  the four GETs above, forwarded to the read listener only (never the admin
  port), behind the **same auth / entitlement as `/snapshot`**. Anything else under
  `/levels/` is 404. No Cloudflare change.

#### 3.4 Matrix switch (revised 2026-11-23 — "levels" means everything follows levels)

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

#### 3.5 On demand: nothing is fetched while the engine is off (2026-12-25)

The level engine is run only when it is wanted. In levels mode the backend polls SPX
for the engine, so with the engine off Matrix goes quiet. There is no Matrix switch.

- **Off:** no authorised feed request for 90 s (`LEVEL_IDLE_SEC`, `app/poller.py`), or
  none since the backend started. Matrix then makes no quote, expiration or chain
  request, in or out of market hours. The loop itself keeps running (it only looks at
  memory), so the market-hours state and Torque's purge at the close still work.
- **On:** in market hours the engine's next request resumes polling within seconds.
- **Off before the day is finished:** the session close and the grading run inside the
  engine, and the daily summary email (4:15 PM ET) reads from it. Restarted the same day,
  it replays the day and closes it. Restarted a later day, it does not go back: an open
  pick stays ungraded and that day gets no summary. The email is retried until midnight
  ET, then dropped. So on a day it was used, stop it only after the email has gone out.
- **Market calendar:** still read from Tradier once per weekday, engine on or off
  (`poller.matrix_session`), plus once after a backend restart and every 10 minutes
  while the read fails. It is kept on purpose: it tells the backend today's
  hours, holidays and half days.
- **`/status`** carries `level_engine_off`. The page shows **Level engine off · paused**,
  takes one last snapshot so the old pick clears, then asks only for `/status` (memory,
  no database) at the closed-market cadence (60 s). `/snapshot` and `/accuracy` stop,
  because each costs an access check in the database.
- **Matrix API** (`/matrix/*`): 503 "level engine off" while paused with old numbers in
  market hours.
- **A crash looks the same:** if the engine dies mid-session, Matrix pauses and says so.
- **Not affected:** Torque, Simmer and the stop guardian keep their own Tradier and
  database use. While the engine is off Simmer has no Matrix SPX bias to read.
- **"Matrix is paused" note (2026-12-31):** a fixed note above the tabs and on the
  sign-in card, pointing to Reflex and Simmer. On / off: `MATRIX_PAUSED_NOTICE` in
  `deploy/.env`, applied by `make deploy-market_matrix`. It is baked into the page, not
  read from the backend, so it shows even with the backend down; it is not linked to
  the engine being on or off.
- **Scope:** levels mode with `LEVEL_FEED_ENABLED=true` only. Engine mode and
  poll-anytime (dev / mock / `FORCE_POLL_WHEN_CLOSED`) poll as before.

### 4. Config — `facades_levels_engine.config` (KEY=VALUE, gitignored, `.example` committed)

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

### 5. Data model (Supabase, new tables, prefix `lvl_`)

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

#### 5.1 Database roles (least privilege)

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

### 6. Levels: entry and SPY→SPX conversion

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

### 7. The level state machine (deterministic core)

#### 7.0 Clusters

Levels (after SPY→SPX conversion) closer than `CLUSTER_PTS` are merged into one
**cluster**: price = mean, names joined, strongest `kind` kept. The state machine
runs on clusters, so bands never overlap. Below, "level" means cluster.

#### 7.1 Per-level state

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

#### 7.2 Scenario mapping (complete)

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

### 8. Agents and the shared board

Agents are **plain functions**, not processes. Each tick, one loop runs them in a
fixed order; each reads the board (this tick's earlier posts + the persisted day
memory) and posts evidence. That ordering guarantees one agent's output is the
next agent's input.

```
tick → [1] state machine → [2] derivatives → [3] up watcher, [4] down watcher
     → [5] risk/reward → [6] strategy → [7] manager (may re-pass 2–6, ≤ MAX_REPASS)
```

Evidence: `{agent, scenario, weight ∈ [−1,1], kind, detail, reason}`.

#### 8.1 Derivatives agent (reuses today's engine output)

Reads the feed's `bias` dict (walls, net GEX/DEX, flow premiums, magnet). Posts:
- `wall_pull`: put/call wall between spot and a target → support / resistance for
  that scenario (weight from wall strength × reach).
- `dex_skew`: net DEX sign → small weight toward up/down.
- `flow`: call vs put premium share → weight toward up/down.
It **does not decide**; up/down watchers read its posts and confirm or discount
them against price action.

#### 8.2 Up watcher and Down watcher (mirror images)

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

#### 8.2b Per-strike premium tracker (revised 2026-12, `brain/premium.py`)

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

#### 8.3 Risk / Reward agent

For the strategy agent's candidates, and for each reach (`near` = next levels,
`extreme` = the day's highest / lowest levels):
- `cost_now` (debit), `value_at_target` (Black-Scholes projection of the legs at
  spot = target level, at the projected time — ported from the Matrix Lookup grid),
  `payoff_multiple = value_at_target / cost_now`, distance in expected moves.
Posts `rr` evidence (doesn't move direction beliefs; informs the pick).

#### 8.4 Strategy agent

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

#### 8.5 Manager (orchestrator)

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

### 9. Situations the spec must handle (acceptance cases)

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
| Engine started mid-session (2026-12-25) | the feed answers 503 until a fresh poll lands; the first tick uses current prices (§3.2) |
| Engine off or crashed (2026-12-25) | Matrix stops fetching after 90 s and shows "Level engine off · paused" (§3.5) |

### 10. Admin page — "Level Engine Management"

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

### 11. Pick contract (what Matrix renders)

Same keys as `engine_pick` (§2), plus:
`source: "levels"`, `pick_id` (for the order dialog, §3.4), `call` (up/down/range/wait/done), `target_level` {price, name},
`invalidation_level` {price, name}, `confidence`, `reason` (one line from the trace),
`rr` {near: {cost, value, multiple, target}, extreme: {…}}.
The tile shows one compact line for `rr`:
`Near: risk $310 → +$900 at 7,280 · Extreme: risk $85 → +$1,400 at 7,320`.

### 12. Grading (the true outcome of every pick — revised 2026-12-07)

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

### 13. End of day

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

### 14. Replay harness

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

### 15. Torque (later phase)

- Reads `lvl_levels` (today) and the latest decision.
- Strike auto-fill snaps to level strikes; a **reach** selector (`Next level` /
  `Extreme`) on strangle / long call / long put.
- TP at the target level, SL at the invalidation level; the guardian exits when
  price reaches them (reusing its re-pricing / exit machinery).

### 16. Phases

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

### 17. Risks and guards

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

---

## Part II — Spread-outcome evaluation + bias trust state

Replaces the current **spot-difference** self-eval with one that grades the
**engine-picked spread's own net premium** moving in its favor — and gates how
picks/accuracy are shown behind a single *bias trust* state.

Status: **BUILT** — `app/evaluator.py` (spread re-pricing), `app/routes/accuracy.py`
(`_trust_state`). This is the engine-mode self-eval; in levels mode picks are graded
by the Level Engine (Part I §12).

### Why

Today `/accuracy` grades only the bias *direction*: did spot move >0.05% the way
the label predicted, 3 min later. It's blind to the actual recommended trade and
gives a naked win-rate % even when the bias is mid-meltdown. The user's ask:
grade the **called-out spread** (the single top/highest-composite engine pick),
in real premium, and stop publishing numbers when the bias is out of sync.

### The one metric (no branches)

For the **engine pick only** (the highest-composite spread shown on top — NOT the
also-ran cards):

1. **At decision (each poll):** save the pick's legs, its entry **mid net
   premium**, and its `spread_type` (credit | debit) onto the `bias_decisions`
   row.
2. **At eval (~3 min later):** re-price the *same saved legs* from the current
   cached chain → new mid net premium. (Re-mark the original legs, not whatever
   pick is on top now — the bias may have rotated.)
3. **Favorable delta** = premium change in the spread's profit direction:
   - **debit** (paid to open): wins as the spread **expands** → `fav = mid_now − mid_entry`
   - **credit** (collected): wins as the spread **decays toward 0** → `fav = mid_entry − mid_now`
4. **Friction band** = ½ × current bid/ask width of the spread (noise floor, so a
   bid/ask bounce isn't scored as a win).
5. **Result:**
   - `fav >  +friction` → **win**
   - `fav <  −friction` → **loss**
   - else → **neutral** (flat / inside noise)

No fixed %/points threshold — *any* real mid improvement that clears fill
friction counts. This is the agreed "3+1 combined" rule: progress on mid,
gated by the bid/ask noise band.

Because the pick is built *from* the bias, a winning spread = the bias direction
paying off in the actual recommended structure. Spot-diff eval is removed.

#### outcomes columns (additive)
`entry_net_premium`, `eval_net_premium`, `favorable_delta`, `friction_band`,
`spread_type` — alongside the existing `result` (win|loss|neutral). Keep
`actual_move_pct`/spot fields for continuity or drop after migration (TBD; lean
keep, they're cheap context).

#### bias_decisions columns (additive)
`pick_legs` (json), `pick_entry_mid` (double), `pick_spread_type` (varchar),
`pick_strategy` (varchar). Null when no pick that poll → not evaluated.

### Cadence (unchanged, clarified)

- A decision is **born every poll** (~15–20s), timestamped.
- The evaluator **wakes every 30s** only to ask "any decision now older than
  `EVAL_WINDOW_MIN` (3m) that I haven't graded?" — grades those **once**, sleeps.
- 30s ≠ grading frequency; it's the check interval (≤30s slack past the 3-min
  mark). Each decision is graded exactly once. It does not re-grade prior evals.

### Bias trust state (drives banner + pick presentation)

A single state computed from graded outcomes + the existing regime counters
(`REGIME_ALERT_CONSEC_LOSSES=3`, `REGIME_CLEAR_CONSEC_WINS=2`; neutrals don't move
counters). The regime evaluation **keeps running** in every state — only what's
*displayed* changes.

| State | When | "Recent outcomes" header | Pick card |
|---|---|---|---|
| **Calibrating** | fewer than `min_graded` (~10) graded outcomes | `Calibrating — N/min graded` (no %) | tag: *confirming edge — sizing in* |
| **In sync** | enough samples, no regime alert | the rolling win-rate % (earned) | normal |
| **Out of sync — paused** | regime alert ON (≥3 consec losses) | `⏸ recalibrating — bias re-syncing (K confirming wins to resume)` | tag: *bias re-syncing — wait for confirmation before sizing up* |
| **Low confidence** | bias card confidence = low (independent of streak) | win-rate shown but muted | tag: *lower-conviction read — confirm before sizing up* |

`K` = wins still needed to clear (`REGIME_CLEAR_CONSEC_WINS − current consec_wins`).

**Paused = quiet, not off:** stop *publishing* the win-rate, keep grading
silently underneath (the clearing wins are detected from those very evals). When
`consec_wins` reaches the clear threshold → alert off → win-rate returns.

#### Pick-card hint (under the top pick)
Shown in Calibrating / Paused / Low-confidence — confidence framing, never
"don't trade" (the tool exists to find the winning play):
> *Bias re-syncing — wait for a confirming win before sizing up.*

Hidden in **In sync**.

### API / UI surface

- `/accuracy/{symbol}` returns: `state` (calibrating|in_sync|paused|low_conf),
  `win_rate` (null unless in_sync/low_conf), `graded`, `wins_to_resume`,
  `display_text`, plus the last N outcome rows (with premium deltas).
- UI: "Recent outcomes" header renders `display_text` verbatim; pick card shows
  the hint when `state != in_sync`. No naked % unless earned.

### Open decisions for the user

1. `min_graded` for leaving Calibrating — propose **10**.
2. Keep the legacy spot-diff columns on `outcomes`, or drop them? Propose keep.
3. Paused picks: relabel + hint only, or also visually dim the cards? Propose
   relabel + hint (don't hide — user may still want to watch).

### Tests

- Unit: favorable-delta + friction-band logic for credit vs debit (win/loss/flat
  across a mid move and a pure bid/ask-bounce that must score neutral).
- Unit: state machine (calibrating→in_sync→paused→resume) off synthetic outcome
  streaks.
- Re-price: saved legs re-marked from a chain where the bias has since rotated to
  a different pick (must mark the ORIGINAL legs).
- Parity: existing 56 JSX-parity tests untouched (engine math unchanged).

### Daily archive + data-quality (implemented)

Raw `bias_decisions`/`outcomes` are **never flushed** — they are the only labeled
ground-truth dataset. Instead the live reads are scoped (regime = today only;
accuracy = rolling window) and each **completed** ET day is rolled up once into
`outcome_daily_summary` (same DuckDB), written by `evaluator.archive_completed_days`
at startup and on ET-day rollover (idempotent; runs even when market closed).

Per `(session_date, symbol)`: `n / wins / losses / neutrals / accuracy_pct`,
`first_ts / last_ts / span_min`, `max_gap_min`, `coverage_pct`, and a **`complete`**
flag = covered ≥75% of the 390-min RTH session **and** no polling gap > 15 min.
Partial days (backend left off, frontend never launched) are **kept but flagged**
`complete=false` so modeling can require full sessions (`WHERE complete`). Tunable
constants live in `evaluator.py` (`_SESSION_MINUTES`, `_MAX_GAP_MIN`, `_MIN_COVERAGE`).

### Roadmap: historical modeling (future features)

The archive above exists to make these answerable — none should ever trigger a
daily flush; they all need longitudinal history:

1. **Threshold tuning** — is `regime_alert_consec_losses=3` / `clear=2` optimal?
   Replay real streaks. Same for `friction_band` and `neutral_band_pct`.
2. **Confidence calibration** — does bias `confidence=low` actually lose more than
   `high`? Today it's an assumption (it's the `low_conf` branch that still
   publishes the win-rate). Prove or kill it from `(confidence → result)` data.
3. **Per-strategy / per-regime edge** — e.g. "does `iron_condor` on NDX in a
   low-conviction regime actually win?" Join `pick_strategy` + regime state to
   outcomes over time. (`pick_strategy` is already persisted per decision.)
4. **Engine drift detection** — is accuracy trending down week-over-week (model
   going stale)? Chart `outcome_daily_summary.accuracy_pct` over `complete` days.

Note: the live regime streak is intentionally **strategy-agnostic** (a bias-trust
signal, not a per-strategy tracker); (3) is an offline modeling view, not a change
to the live gate.

---

## Part III — Debit smart strike picker + per-ticker profiles

Backend-authority strike selection for **debit verticals** (`bull_call`,
`bear_put`). Credit spreads, condors and flies are unchanged.

### Why

The legacy builder anchors a debit spread's long leg at `delta = 1 - target_delta`.
With a 0.20–0.30 short-delta target that lands the long at ~0.70–0.80 delta — deep
ITM. A deep-ITM debit vertical enters near its max value: tiny net delta, almost no
room to expand, wide markets. It barely moves on a real directional push (sluggish /
flaky / no gains).

Pros build directional debits **OTM-OTM**: long the gamma-rich strike just out of the
money (~0.40 delta), short **sold into the expected target** (GEX magnet wall → nearest
high-OI strike → 1× expected move). "Buy the move, sell the wall." Cheap, convex,
expands fast toward the target.

### How

`app/strike_profiles.py`:
- `StrikeProfile` — per-ticker config (dataclass).
- `pick_debit_strikes(...)` — deterministic OTM-OTM selection: long by delta band (or
  `long_offset_pts`), short clamped into the width window + `short_min_delta` floor,
  snapped to listed strikes, liquidity-gated. Returns `{short, long, logic}`.
- `resolve_profile(db, symbol)` — symbol row → saved `DEFAULT` row → built-in default.

Wired through `build_vertical(... spot, walls, profile, aggressiveness)` and
`generate_candidates(... spot, profile)`; `engine.compute_engine_output(...,
strike_profile=...)`; the **poller** resolves the profile each cycle (live edits apply
next poll). All new params default to off → legacy behavior, so the 56 JSX-parity tests
are untouched (picker only fires when a profile + spot are passed).

The chosen candidate carries `strike_source: "smart_picker"` and a human-readable
`strike_logic` string (e.g. *"OTM debit: long 5010 (|Δ|0.42, 10 pts OTM) · short 4965
(|Δ|0.18) sold into magnet wall · width 45 pts"*), surfaced on the snapshot payload.

### Profile fields

| field | meaning |
|---|---|
| `enabled` | off → legacy deep-ITM path |
| `long_delta_lo/hi` | long-leg |Δ| band (gamma-rich, just OTM) |
| `long_offset_pts` | if set, overrides the band: long ~N pts OTM from spot |
| `short_min_delta` | floor so the short still carries premium |
| `min/max_width_pts` | width window; `None` = derive from expected move |
| `target_source` | `wall` → `oi` → `move` (where the short is sold) |
| `round_snap` | listed-strike spacing (SPX = 5; 0 disables) |
| `min_oi` / `min_vol` | liquidity gate |

The Conservative/Balanced/Aggressive fan maps to aggressiveness −1/0/+1, scaling the
width window and shifting the long delta.

### Persistence + API

DuckDB table `strike_profiles` (db.py), seeded with `DEFAULT` + `SPX` on first migrate
(`INSERT OR IGNORE`, never clobbers edits). **No deploy migration script** — the table is
DuckDB (not Supabase), so it self-creates + seeds when the backend boots; `make db-push`
(Supabase-only) is unrelated.

**Admin-only** (`router = APIRouter(dependencies=[Depends(require_admin)])`). When
`AUTH_ENABLED=true`, only the server admin token grants access (`X-Admin-Token: <ADMIN_API_TOKEN>`);
a regular signed-in Supabase user gets **403**, anonymous **401**. No-op when
`AUTH_ENABLED=false` (dev).

- `GET  /strike-profiles` — list all
- `GET  /strike-profiles/{symbol}` — symbol row, else effective fallback (`is_default`)
- `PUT  /strike-profiles/{symbol}` — create/replace (takes effect next poll cycle)

### Seeded defaults

- **SPX**: `long_delta 0.38–0.46`, `short_min_delta 0.12`, `min/max_width 20/50 pts`,
  `target_source wall`, `round_snap 5`, `min_oi 50`.
- **NDX**: same delta band; `min/max_width 75/200 pts`, `round_snap 25`, `min_oi 10`
  (Nasdaq-100 trades ~4× SPX in points and is thinner, so the window/snap scale up and
  the liquidity gate eases). Confirm the listed strike grid for your expirations — NDX
  spacing varies — and tune live via the API.

Add more tickers by `PUT /strike-profiles/{symbol}` (and list them in the backend's
`SYMBOLS=` config so the poller fetches them). Unconfigured symbols inherit `DEFAULT`.

### Tests

`tests/strike_profiles/test_picker.py` — OTM-OTM selection, magnet anchoring, width
clamp, aggressiveness spread, and the legacy-fallback / no-profile-identical guarantees.

---

## Part III-B — Strike Profiles admin page (build spec)

Status: **BUILT** — `market/backend/ui/strike_profiles.html`, served at
`GET /strike-profiles/admin`.

Handoff for a UI session. Build an **admin-only** page to view + edit every
per-ticker debit strike profile. Backend (API, auth, DB) is already done — this is
purely the page. Context: Part III above (what profiles do),
`docs/torque_spec.md` (the auth/serving pattern to mirror).

### Goal

A single page where the server owner can:
- list all saved profiles (`DEFAULT` + per-ticker),
- edit any profile's fields and save,
- add a profile for a new symbol,
- see which symbols fall back to `DEFAULT` (no own row).

These control how the engine builds **debit** verticals (bull_call/bear_put) per
ticker. Saves take effect on the next poll cycle (~15s). No live trading happens
from this page — it's config only.

### Auth (must match Torque exactly)

Every endpoint is admin-gated. Two accepted credentials, same `ADMIN_API_TOKEN`
the Torque page uses:
- `?token=<ADMIN_API_TOKEN>` query param (browser nav), OR
- `X-Admin-Token: <ADMIN_API_TOKEN>` header (fetch/XHR).

Behavior when `AUTH_ENABLED=true`: anonymous → **401**, signed-in non-admin user →
**403**, admin token → **200**. When `AUTH_ENABLED=false` (dev) the gate is a no-op.

**Page-serving requirement:** serve this page from the backend the same way Torque
is served (see `app/routes/torque.py` → `_page_authorized` + `FileResponse`). The
top-level GET that returns the HTML shell must accept `?token=` and 401 with a short
"append ?token=" message otherwise. Then the page's own fetch calls should forward
the token — simplest is to read `token` from `location.search` and append it to every
API URL (the Torque page does this). Do NOT hardcode the token in the file.

Suggested route: `GET /strike-profiles/admin` → serves the HTML. Put the file at
`market/backend/ui/strike_profiles.html` (sibling of `ui/torque.html`) and register
it in `app/routes/strike_profiles.py` (or a small dedicated route module) mirroring
the Torque page route. Keep the JSON API router admin-gated as it already is.

### API contract (already live)

Base URL = backend host (prod = `https://edge.facades.trade`; local =
`http://127.0.0.1:8789`).

#### `GET /strike-profiles`
List all saved rows.
```json
{ "profiles": [
  { "symbol": "DEFAULT", "enabled": true, "long_delta_lo": 0.38, "long_delta_hi": 0.46,
    "long_offset_pts": null, "short_min_delta": 0.12, "min_width_pts": null,
    "max_width_pts": null, "target_source": "wall", "round_snap": 0.0,
    "min_oi": 0, "min_vol": 0 },
  { "symbol": "SPX", "...": "..." }
] }
```

#### `GET /strike-profiles/{symbol}`
The symbol's own row if present, else the effective fallback flagged as default.
```json
{ "profile": { "...": "..." }, "is_default": false }
```
`is_default: true` means there is no row for this symbol; the returned profile is the
`DEFAULT` row (or built-in). Use this to show a "inherits DEFAULT — create override?"
state.

#### `PUT /strike-profiles/{symbol}`
Create or replace. **Full-object replace**, not a patch: any field omitted from the
body is set to its built-in default, NOT kept from the existing row. So the UI must
load the current values, let the user edit, and send the **entire** object back.

Request body:
```json
{ "enabled": true, "long_delta_lo": 0.38, "long_delta_hi": 0.46,
  "long_offset_pts": null, "short_min_delta": 0.12, "min_width_pts": 20.0,
  "max_width_pts": 50.0, "target_source": "wall", "round_snap": 5.0,
  "min_oi": 50, "min_vol": 0 }
```
Success: `{ "ok": true, "profile": { ...echoed... } }`.

### Fields (form spec)

| field | control | range / values | meaning |
|---|---|---|---|
| `symbol` | text (path, not body) | uppercased server-side | ticker; `DEFAULT` is the fallback row |
| `enabled` | toggle | bool | off → legacy deep-ITM path for this symbol |
| `long_delta_lo` | number | 0.0–1.0 | long-leg |Δ| band low (gamma-rich, just OTM) |
| `long_delta_hi` | number | 0.0–1.0, ≥ lo | long-leg |Δ| band high |
| `long_offset_pts` | number or blank | ≥ 0 or null | if set, overrides the delta band: long ≈ N pts OTM from spot |
| `short_min_delta` | number | 0.0–1.0 | floor so the short still carries premium |
| `min_width_pts` | number or blank | ≥ 0 or null | width floor; **blank = derive from expected move** |
| `max_width_pts` | number or blank | ≥ 0 or null, ≥ min | width cap; **blank = derive from expected move** |
| `target_source` | select | `wall` \| `oi` \| `move` | where the short is sold: magnet wall → high-OI strike → 1× expected move |
| `round_snap` | number | ≥ 0 | listed-strike spacing for snapping (SPX = 5; 0 = off) |
| `min_oi` | integer | ≥ 0 | liquidity gate (open interest) |
| `min_vol` | integer | ≥ 0 | liquidity gate (today's volume) |

Nullable fields (`long_offset_pts`, `min_width_pts`, `max_width_pts`): render an
empty input as `null` (meaning "auto / derive"), not `0`. Make this obvious in the UI
(placeholder like "auto").

### Client-side validation (mirror the server's 422s)

The server returns **422** for:
- `long_delta_hi < long_delta_lo`
- `max_width_pts < min_width_pts` (when both set)

Validate these before submit and surface the message inline. Also clamp the numeric
ranges in the table above; the API enforces them too (pydantic `ge/le`/`pattern`).

### UX

- **List view:** table of all profiles, one row per symbol. Show key columns
  (enabled, long band, target_source, width, snap, min_oi). Mark the `DEFAULT` row.
- **Edit:** click a row → form (modal or inline) prefilled from
  `GET /strike-profiles/{symbol}`. Save → `PUT`, then refresh the list.
- **Add symbol:** input for a new ticker → opens an empty/`DEFAULT`-seeded form →
  `PUT /strike-profiles/{NEW}`.
- **Fallback indicator:** if you let the user open a symbol with no row
  (`is_default: true`), show "inherits DEFAULT" and a "Create override" affordance.
- Show a small note: "Saves apply on the next poll cycle (~15s)."
- No delete endpoint exists yet — either omit delete, or request a
  `DELETE /strike-profiles/{symbol}` be added (backend change; flag it, don't fake it).

### Style

Match the existing market UI / Torque look (`market/ui/index.html`,
`market/backend/ui/torque.html`) — dark theme, `font-num`, the same card/stat idiom.
Reuse their CSS conventions rather than inventing a new visual language.

### Out of scope

- Credit spreads / condors / flies — they don't use profiles yet (future phase).
- No live order placement from this page. Config only.

---

## Part IV — Matrix → Postiz: events, read-only API, snapshot rendering

**This is written for the Postiz integration, not a change request against
Matrix's own product.** Nothing here needs to ship before soljet-postiz's own
build starts — it exists so that when someone *does* build it, the engine
side and the Postiz side agree on the contract in advance, the same way
Simmer's `docs/simmer_path_a_spec.md` › "Snapshot render endpoint (simmer-snap)" and the
event-publisher section already do for Simmer. Postiz's side of this same
plan (post moments, screenshot design, gating philosophy) is
`soljet-postiz/docs/matrix_integration.md` — read that first for the "why,"
this doc is the "what the engine needs to expose."

Matrix's engine and UI already exist and need no redesign for this
(`strategy_engine.py`, `bias_engine.py`, `evaluator.py`, `dealer_exposures.py`,
`app/routes/accuracy.py`, `market/ui/`). What's missing is purely additive: a
Pub/Sub event publisher, a read-only API, and snapshot-render endpoints —
exactly the three things Simmer's engine had to add on top of its own
already-working readiness logic (see `docs/simmer_path_a_spec.md`'s "What EdgeLane must
provide" for that precedent).

### 1. Event publisher — `app/matrix_events.py`

Mirror `app/simmer_events.py` almost exactly: a lazy-singleton
`PublisherClient`, best-effort and **never raises** (posture matches
`emailer.py` — an events outage can never fail or slow anything else), a
deterministic `event_id` so retries/re-publishes dedupe downstream.

**Own topic, not Simmer's** — this was an explicit design decision on the
Postiz side, not an oversight: `facades.matrix-events`, not
`facades.ticker-events`. New config (`config.py`, alongside the existing
`simmer_events_enabled` / `facades_events_topic`):

```python
matrix_events_enabled: bool = Field(default=False)
matrix_events_topic: str = Field(default="facades.matrix-events")
```

Message shape (attributes only, body empty — same convention):
```
product   "matrix"
symbol    e.g. "NVDA"
state     one of the 6 states in §2
expiry    the option expiration (YYYY-MM-DD), or "" when unknown
event_id  MTX-<SYM>-<YYMMDD>-<state>   (deterministic per symbol+UTC day+state)
```

IAM: whichever SA publishes needs `roles/pubsub.publisher` on
`facades.matrix-events` specifically — it does **not** need to be
`facades-poster-sa` (that's the Postiz-side runtime SA); reuse EdgeLane's own
backend SA and add the one binding, same as Simmer's requirement.

### 2. The six states, and where each one's signal already lives

| state | fires when | already-computed source |
|---|---|---|
| `pick_selected` | the engine's top strategy pick changes | `strategy_engine.py::pick_best_candidate()` — fire when its result differs from the last-published pick for that symbol |
| `bias_aligned` / `bias_diverged` | the bias-trust relationship to the engine pick changes | `app/routes/accuracy.py`'s bias-trust `state` field (`in_sync` ↔ `low_conf`/`calibrating`/`paused`) — fire on a transition, not on every poll |
| `win_rate_notable` | a recovery (loss streak → win) or a high-win-frequency stretch — **not a daily post, only when earned** (see §3) | `evaluator.py`'s per-symbol `consec_wins_by_symbol` / `consec_losses_by_symbol` / `regime_alert_active_by_symbol`, and `accuracy.py`'s rolling `win_rate` (already tiered at `pill_green_pct=60.0` / `pill_red_pct=40.0` in `config.py` — reuse those thresholds, don't invent new ones) |
| `session_open` | start of trading day | `dealer_exposures.py`'s `key_levels: {call_wall, put_wall, vex_wall, tex_wall}` — skip silently if nothing about that day's walls is worth a chip |
| `grid_digest` | periodic full-grid share, target ~2×/week | fire only when enough of the 8-strategy grid changed since the last digest — engine's call, not a blind cadence |
| `daily_recap` | best/worst composite-score pick of the day, once/day | the same composite/tag data `pick_best_candidate()` and the grid's status pills (BROKEN/HEALTHY/LIQ HIGH/MARGINAL/etc.) already carry |

The engine-pick chip's existing `_HINT_TEXT` in `accuracy.py`
("Bias re-syncing — wait for a confirming win before sizing up.") is a real
example of what `pick_selected` and `bias_diverged` posts would show — it's
already user-facing copy, not something new to write.

### 3. `win_rate_notable`, concretely

Per the brainstorm this was built from: **no daily obligation, only fire on
something earned.** Two concrete rules, either one sufficient:

1. **Recovery**: `regime_alert_active_by_symbol[sym]` transitions
   `True → False` — i.e. `consec_wins_by_symbol[sym]` just reached
   `regime_clear_consec_wins` (default 2) after a losing streak had tripped
   `regime_alert_consec_losses` (default 3). This is literally "recovered
   from losses to a win."
2. **High-frequency win stretch**: rolling `win_rate` (from `accuracy.py`)
   crosses into the `green` tier (`>= pill_green_pct`, default 60%) from
   below, with `graded >= eval_min_graded` (default 10) so it's not noise on
   a tiny sample.

**Where to compute this: augment the existing `evaluator.py` sweep, don't add
a separate watcher.** That sweep already runs every ~30s, already updates
`consec_wins`/`consec_losses`/`regime_alert_active` per symbol, and already
has the before/after state needed to detect exactly these transitions — it's
the one place that can tell "did this just change" without re-deriving state
from scratch. A standalone watcher would just re-read the same state a moment
later on its own clock: redundant infra, and a second place that can drift out
of sync with the grading logic itself. The one precaution worth taking: make
the `matrix_events.publish_transition(...)` call at the end of that sweep
best-effort and non-blocking — mirror `simmer_events.py`'s own posture (log
and swallow, never raise) — so a transient Pub/Sub hiccup can never stall
grading. Same interval, not a separate loop.

### 4. Read-only API

Same shape as Simmer's (`GET /simmer/ready`, `GET /simmer/state/<SYM>?block=`),
bearer `MATRIX_API_TOKEN` (a new, separate token from `simmer-api-token`):

- `GET /matrix/state/<SYM>?block=pick|grid|bias|win_eval|walls` — the data
  each post moment's copy template needs, split by block the same way
  Simmer's `?block=card|score|gates|sentiment|evolution` is.

### 5. Snapshot render endpoints — the lesson from Simmer's own bug

Simmer's first snap implementation screenshotted the live
`simmer.facades.trade` SPA directly and it silently only ever captured the
sign-in dialog — that page sits behind a user-login session a headless
browser doesn't have. The fix (already shipped, see `docs/simmer_path_a_spec.md` ›
"Snapshot render endpoint") was a dedicated, server-rendered, bearer-authed
endpoint that never touches the SPA or a user session. Matrix should launch
with that pattern from day one instead of repeating the bug:

```
GET /matrix/snap/<SYM>?view=engine_pick|strategy_grid|bias_chip|walls_chip|win_eval_grid
Authorization: Bearer MATRIX_API_TOKEN
→ standalone HTML card (inline CSS, no SPA, no user session) —
  app/matrix_snap.py::render_snap_card, mirroring app/simmer_snap.py
→ [data-snap="<view>"] wraps just that one crop
```

`engine_pick` and `strategy_grid` can be built directly from the two UI panes
already shared with Postiz (the "ENGINE PICK" chip and the 8-card "STRATEGIES"
grid); `bias_chip`, `walls_chip`, `win_eval_grid` render data that already
exists (`accuracy.py`, `dealer_exposures.py`, the eval grid) but has no
standalone crop view yet.

### Status — shipped 2026-09-13

All of it is now in the repo; this section is the map, the rest of the doc stays
as the rationale.

| Piece | Where |
|---|---|
| §1 publisher | `app/matrix_events.py` + `matrix_events_*` / `matrix_api_token` in `config.py` |
| §2 six states | `app/matrix_signals.py` — transition detection, one publish per real change |
| §3 evaluator hook | end of `evaluator.py::evaluate_pending` (no separate watcher, as specified) |
| poll-side hook | end of `poller.py::poll_symbol`, gated on `persist` |
| §4 read-only API | `app/routes/matrix.py` → `GET /matrix/state/{SYM}?block=` |
| §5 snap render | `app/matrix_snap.py` + `GET /matrix/snap/{SYM}?view=` |
| provisioning | `ops/matrix/edgelane_provision.sh`, `make matrix-postiz-integrate` |
| tests | `market/backend/tests/matrix/` |

Config to set in `edgelane_market.config` (all dark by default — the publisher
stays off and the API returns 401 until these are filled):

```
MATRIX_EVENTS_ENABLED=true
MATRIX_EVENTS_TOPIC=facades.matrix-events
MATRIX_API_TOKEN=<Secret Manager: matrix-api-token>
GCP_PROJECT=<project>
```

Two notes for the Postiz side:

* **`pick_selected` keys on the structure, not the score.** Strategy + label +
  strikes. Composite score drifts every poll, so including it would make every
  poll look like a new pick.
* **`event_id` can now carry a discriminator** — `MTX-<SYM>-<YYMMDD>-<state>`
  optionally followed by `-<8 hex>`. States that truly happen once a day
  (`session_open`, `daily_recap`, `grid_digest`) keep the bare id. States that
  can legitimately recur carry one: `pick_selected` hashes the pick's legs,
  `win_rate_notable` the milestone reason, `bias_*` the transition. The suffix
  is stable for the same real event, so a retry still dedupes — but the day's
  second genuine pick is no longer swallowed as a duplicate of the first, which
  is what happened before this.
* **A pick must hold `pick_min_dwell_polls` (default 3, ~48s) to count.** The
  engine's top pick flickers — it can change and change back inside a minute.
  The same knob gates the win rate (`db._EPISODE_CTE`) and the `pick_selected`
  chip, so Matrix never posts a pick its own score ignores. Measured on real
  history the win rate is unchanged by it (44–53% W/(W+L) at every threshold
  from 1 to 8 polls); it only removes flickers.
* **`grid_digest` needs both a cooldown and a real change** (~60h, ≥3 of the 8
  cards). Cadence alone posts a grid nobody is looking at; change alone fires
  several times on a choppy session.

### Closed (2026-09-17): `pick_selected` fired on a BROKEN/diverged pick

**Incident:** on 2026-09-17 SPX sat in a losing Bear Put with bias diverged.
The engine kept re-striking new legs on it every poll — legitimately a new
`_pick_key` each time (legs/strikes changed, which is exactly what that key
is supposed to catch) — so `pick_selected` fired repeatedly, each post
carrying `health: "BROKEN"` and the same "edge assumption didn't hold up /
Bias re-syncing" copy, just a different composite score (61.3, then 59.0).
Postiz has a local min-gap backstop now (`MATRIX_MIN_GAP_HOURS_PICK_SELECTED`
in `soljet-postiz/products/facades/matrix_tier.config`), but that's insurance
only — the real fix belongs here.

**Root cause:** `on_snapshot()`'s `# 1. pick_selected` block gates purely on
`_pick_key` changing + `pick_min_dwell_polls`. It never looks at the pick's
own `health` field (`strategy_engine.py` sets `"HEALTHY"` / `"BROKEN"` / `"DO
NOT TRADE"` / etc. — see `routes/matrix.py:104`) or at bias-trust state
(`state.last_trust_state[sym]`, already tracked in this same module, updated
by `on_evaluation()` a few lines below). So a structurally "new" pick posts
regardless of whether it's actually any good.

**Policy decision:** `pick_selected` should not be a raw signal feed — it
exists to show the tool is sharp, not to broadcast every re-strike. Target is
a couple of these a day, not one per poll.

**Fix needed, in `on_snapshot()`'s pick_selected block:**
1. Skip firing (still update `cur_pick_key`/`cur_pick_polls`/`last_pick_key`
   bookkeeping so a later recovery isn't swallowed as "already announced",
   just don't call `_fire`) whenever `pick.get("health")` is `"BROKEN"` or
   `"DO NOT TRADE"`, **or** `state.last_trust_state.get(sym) != "in_sync"`.
2. Prefer not to fire the instant health/bias flips back to good either —
   reuse the earned-recovery pattern `win_rate_notable` already has
   (`recovered` / `crossed_green`, gated on real graded wins, not just a
   state flip) so a pick only gets announced once it's proven itself again,
   not the moment it re-syncs.

**Fixed as specified** (`matrix_signals._pick_block_reason`). A pick is now
announced only when ALL of these hold:

| gate | suppressed when |
|---|---|
| structure | `health` is `broken` / `capital_trap`, or the verdict is `do not trade` |
| bias | `last_trust_state[sym] != "in_sync"` — **unknown counts as not in sync**, so nothing posts before the grader has an opinion |
| recovery | previously suppressed and `_recovery_earned()` is false: the regime pause must be off AND `consec_wins >= 1` — a real graded win, not a flag flip |

Two deliberate choices worth knowing:

* **`last_pick_key` is only set when a chip actually fires.** It means "last
  ANNOUNCED", so a pick held back while broken can still be announced later if
  it recovers, rather than being swallowed as already-said. The run counters
  (`cur_pick_key` / `cur_pick_polls`) do advance while suppressed, as specified.
* **The chip now carries the takeaway** — `win_rate`, `graded` and
  `trust_state` ride along as attributes, so the post can say how the engine has
  been doing rather than being a bare signal with nothing to judge it against.

Every suppression logs its reason (`pick_selected suppressed (health=broken)`),
so the quiet is auditable rather than mysterious. Postiz's
`MATRIX_MIN_GAP_HOURS_PICK_SELECTED` backstop can stay as insurance.

### Closed (2026-09-22): `win_rate_notable` fired on a bad rolling win rate

**Incident:** on 2026-09-22, three `win_rate_notable` posts went out with
headline numbers of 45% (SPX), 15% (NDX), and 10% (NDX) — all over a 20-trade
rolling window. `win_rate_notable` exists to show the tool proving itself
("no daily obligation, only fire on something earned" — §3 above), and a 10%
or 15% win rate is not that; announcing it as "notable" reads as the opposite
of the intended showcase.

**Root cause:** `matrix_signals.py::on_evaluation()`, the `# 6. win_rate_notable`
block (currently ~lines 417–434):

```python
alert = bool(evaluator_state.regime_alert_active_by_symbol.get(sym, False))
prev_alert = state.last_regime_alert.get(sym)
tier = _tier(pct, graded, green, red)
prev_tier = state.last_win_tier.get(sym)

recovered = prev_alert is True and alert is False
crossed_green = (prev_tier is not None and prev_tier != "green"
                 and tier == "green" and graded >= min_graded)
if recovered or crossed_green:
    reason = "recovery" if recovered else "win_streak"
    published.append(_fire(sym, "win_rate_notable", expiry, ...))
```

`recovered` only checks that `regime_alert_active_by_symbol` just flipped
`True → False` — i.e. `consec_wins_by_symbol[sym]` reached
`regime_clear_consec_wins` (default 2) after a losing streak. It never checks
`pct` (the rolling `win_rate` over the `eval_rolling_window`, default 20
trades). So a symbol can go 2-for-20 recently, clear the alert flag purely on
those 2 consecutive wins, and get announced as "notable" while the actual
20-trade win rate is still 10–15%. `crossed_green` doesn't have this problem
(it explicitly requires `tier == "green"`, i.e. `pct >= pill_green_pct`) —
only the `recovered` branch is unguarded on `pct`.

**Fix needed:** add a floor on `pct` to the `recovered` condition — e.g.
`recovered = prev_alert is True and alert is False and pct >= red` (using the
same `pill_red_pct` threshold already in scope, default 40.0), or a fixed bar
like `>= 50.0` if `red` is too low a bar for what counts as "notable." Either
way, "the losing streak just ended" should not by itself be sufficient — the
rolling number the post actually displays needs to clear some real bar too.
Postiz's `compose_matrix()` win_rate_notable template just renders whatever
`win_rate`/`graded` the card carries verbatim, so whatever bar is chosen here
is the only gate — there's no downstream filtering on the Postiz side for this
one (unlike `pick_selected`, which now also has a local min-gap backstop).

**Fixed.** Confirmed from the logs first: all five `win_rate_notable` publishes
on 2026-09-22 were the `recovery` branch (event-id suffix `8b60e9d7` =
`sha1("recovery")`), none were `win_streak`. `recovered` now also requires
`graded >= eval_min_graded` **and** `pct >= 50.0`
(`matrix_signals._NOTABLE_MIN_WIN_PCT`). 50 rather than `pill_red_pct` (40):
the post *headlines* this number, and a 41% "notable" is still not a showcase.
Because `pct` is wins/n with neutrals in the denominator, 50% means wins at
least match losses-plus-pushes. A lifted-but-unqualified recovery logs
`win_rate_notable suppressed (recovery at 15% over 20 graded — below the 50% bar)`.
`crossed_green` was already correct and is unchanged.

### New state (2026-09-22): `pick_result` — closing the loop

The feed announced picks but never said how they turned out, which is the one
thing that actually shows the tool's performance. `pick_result` reports the
outcome of **each pick that `pick_selected` announced**, once its run ends.

| | |
|---|---|
| fires when | the announced pick's run closes (engine moves to a different pick) and its final poll is graded (grace: 15 min, then the last grade it did get) |
| grade | the run's **last** grade before the engine moved on — identical to how the win rate grades an episode (`db._EPISODE_CTE`), so the two never disagree |
| posts | `win` and `loss`. **Losses are posted on purpose** — a feed that only reports its wins is marketing. `neutral` is skipped: "didn't clear the bid/ask noise" has no takeaway |
| event_id | `MTX-<SYM>-<YYMMDD>-pick_result-<8 hex>`, where the suffix is the **same pick hash as its `pick_selected`** — the poster can thread the result under the original post |
| attributes | everything `pick_selected` carried, plus `result`, `entry_premium`, `exit_premium`, `favorable_delta`, `held_minutes`, `announced_at` |
| gives up | if the run never closes within 8h (logged) |

Only announced picks get a result — so it inherits every `pick_selected` gate
(health, bias in sync, earned recovery, dwell). Nothing that wasn't posted is
ever reported on.

**Postiz side needs:** a `pick_result` template (it's a 7th state, beyond the
§2 table), and there's no dedicated snap crop yet — the attributes carry the
full story, but `engine_pick` shows the *current* pick, not the graded one.

Known limitation: pending results live in memory, like `daily_recap`'s tally —
a backend restart between announcement and outcome drops that result.

### Summary for whoever picks this up

Net new in this repo: `app/matrix_events.py`, the `matrix_events_*` config
keys, a hook in `evaluator.py`'s existing sweep, `app/matrix_snap.py`,
`/matrix/state/*` + `/matrix/snap/*` routes, and the `matrix-api-token`
equivalent of `simmer-api-token`. Nothing about Simmer's own topic, publisher,
or endpoints changes.

### Policy (2026-09-23): the engine only posts what's worth showing

Set by the product owner after going round on this several times: **the engine
itself judges whether an event is meaningful; only then does it post.** Not
every flip, not every pick, not every recovery.

One bar for anything that puts a track record in front of the world —
`matrix_signals._SHOW_MIN_WIN_PCT = 55.0`, **strictly above**, on at least
`eval_min_graded` picks:

| event | posts only when |
|---|---|
| `pick_selected` | all earlier gates **and** the record it carries as its takeaway is > 55% |
| `bias_aligned` | bias agrees **and** the record behind it is > 55% (the 2026-09-23 card went out at 45%) |
| `bias_diverged` | a real **pause** (genuine loss streak) off a record we had been showing. `low_conf` / `calibrating` wobbles never post |
| `win_rate_notable` | recovery now needs > 55% (was ≥ 50%); `crossed_green` is ≥ 60% already |
| `pick_result` | unchanged — it reports on a pick we already posted, and gating that on the record would be cherry-picking |

Every suppression logs why, e.g. `bias_aligned suppressed (calibrating>in_sync,
record below the show bar)`.

**Bias chip (corrected):** the `bias_aligned` / `bias_diverged` posts are about the PICK, so the card carries only the picked strategy's own numbers — composite as the headline, then structure, Net, Max P / Max L, POP, EV / Adj EV, health / liquidity / verdict, and the engine's graded record. No market-direction data (the bias engine's wall-based score, its label/confidence, GEX, walls): the composite never uses it. That belongs only on a post that is *about* direction — `walls_chip` / `session_open`.

### Engine vs market — kept apart (2026-09-23)

Matrix has two independent opinions, and no card or event mixes them:

| | ENGINE | MARKET |
|---|---|---|
| what | the picked strategy, its composite (0–100), the graded record of picks | the bias engine's direction (signed −100…+100 from dealer walls), confidence, GEX, walls |
| cards | `engine_pick`, `bias_chip` (a pick card for the bias posts), `strategy_grid`, `win_eval_grid` | `walls_chip` only — the **market read** |
| events | `pick_selected`, `pick_result`, `win_rate_notable`, `grid_digest`, `daily_recap`, `bias_*` | `session_open` |

The composite never uses the market read, so putting one on the other's card
gives the reader a number or a word they can't trace to what the post is about.

* **`walls_chip` is now the full market read** (the `session_open` card):
  direction + strength headline (`90` / `bearish · of 100`, never a red `−90`),
  confidence, spot, call/put walls with strength, VEX/TEX, expected move, net
  GEX in readable units. Nothing about the pick. `session_open` carries the same
  as attributes: `bias_label`, `bias_direction`, `bias_strength`, `confidence`,
  `expected_move`, the walls.
* **Leak fixed on the engine cards.** The accuracy route's `display_text`
  appends "— lower-conviction read" when the **bias** confidence is low, and
  its `state` can be `low_conf` for the same reason. `win_eval_grid` and the
  pick card's record row now build their wording from engine facts only
  (`paused` / `calibrating` / `active`).
* **Pick events no longer carry `trust_state`** (it can be the bias-derived
  `low_conf`); they carry `engine_state` instead. **Postiz: if a template reads
  `trust_state` on `pick_selected` / `pick_result`, switch it to `engine_state`.**
  The `bias_*` events keep `trust_state` — they are about that relationship.

### A pick must hold 5 minutes before it's a call (2026-09-29)

**Incident:** a `pick_result` went out as "Bear Call lost. $0.88 to $1.45. Held
0 min." The pick had been announced after only the grading dwell (3 polls,
~48s), the engine dropped it within about a minute, and that run was then
graded and posted as if it were a trade. Nobody trades a sub-minute pick; it
was noise dressed as a result.

**Fix:** `matrix_signals._ANNOUNCE_MIN_HOLD_MIN = 5.0`.

* `pick_selected` announces only once the pick has **held 5 minutes** (measured
  from when its run began). Before that it is "not yet a call" — re-checked
  each poll, and *not* counted as a quality failure, so it doesn't trip the
  earned-recovery gate.
* `pick_result` is never reported for a run shorter than 5 minutes (defensive:
  it already only follows announced picks).

The grading dwell (`pick_min_dwell_polls`) is unchanged — it drops flickers
from the win rate; announcement is a higher bar on top of it. Every announced
pick is still a graded pick, never the reverse.

### The ledger — engine records, poster reads (2026-09-29)

**Before:** the Pub/Sub message carried attributes only, so the GCP poster
called BACK into EdgeLane over the tunnel twice per post — `GET /matrix/state`
for the numbers and wording, and the snap service loaded `GET /matrix/snap` for
the image. Both rendered from the snapshot at *fetch* time, so a post could show
a later state than the event it described.

**Now:** the engine writes one row per postable event to Supabase
`public.matrix_event_ledger` (migrations 0017 + 0018), holding everything the
post needs **frozen at the moment the engine detected it**:

| column | what |
|---|---|
| `event_id` | same deterministic id as the Pub/Sub message (unique) |
| `event_at` | when the engine detected it |
| `attributes` | the event attributes |
| `data` | the `pick` / `grid` / `bias` / `win_eval` / `walls` blocks (+ `card_pick` for a past pick) |
| `snap_view`, `snap_html` | the card, as standalone HTML |
| `status` | `pending` → `claimed` |

Flow:

1. `matrix_signals._fire()` deep-copies the snapshot **synchronously** (before
   any later poll can change it), then in the background builds the row
   (`matrix_ledger.build_row`), writes it, and **only if the write succeeded**
   publishes the message with `ledger=1`, `event_at`. No row, no message.
2. The poster (soljet-postiz `bin/matrix_poster.py`) claims the row, composes
   from its `data`, and sends `snap_html` to `matrix-snap`, which renders it with
   `set_content` (all network blocked — the card is self-contained). Nothing
   calls back into EdgeLane.
3. After a successful post the poster deletes the row (`matrix_ledger_done`).
   Every run also prunes rows from before today, ET (`matrix_ledger_prune`) —
   the ledger is a rolling queue, not an archive.

`pick_result` and `daily_recap` are about a PAST pick, so their card is rendered
from that pick (kept at announcement), never from whatever the engine shows now.
The poster writes an event in the **past tense** when it is inherently past
(`pick_result`, `daily_recap`) or more than 10 minutes old when composed, and
drops live advice ("wait for a confirming win…") from past events.

**Access — least privilege.** The poster does NOT hold the Supabase service key
(that key can decrypt users' broker tokens). It holds a ledger-only token
(Secret Manager `matrix-ledger-token`; only its sha256 is stored, in
`matrix_ledger_secret`) and calls four `SECURITY DEFINER` functions that touch
nothing but this table: `peek` (dry-run, doesn't consume), `claim` (atomic;
a claim older than 15 min is re-claimable), `done`, `prune`. RLS is on with no
policies, so the browser and signed-in users can't read the table at all.

**Wins only.** The poster skips losing `pick_result`s without claiming them, so
their rows stay available for the planned loss-post feature (1/week, ≤20% loss,
"the engine warned" framing — design pending).

**Verified 2026-09-29:** real row written from the live SPX snapshot → read back
from Supabase → claim / re-claim (refused) / done; local poster dry-run and the
DEPLOYED poster (no-traffic dry-run revision) both composed from the ledger and
produced the PNG from the stored HTML, with zero `/matrix/state` or
`/matrix/snap` requests reaching EdgeLane.

The `/matrix/state` and `/matrix/snap` endpoints still exist (legacy messages
without `ledger=1`, and for debugging); nothing in the normal path uses them.

---

## Part V — Butterfly breakeven + profit-taking (notes)

Status: **PLANNED** — raw notes for the open item "Fly breakeven + profit-taking"
(`docs/open_items.md`); not built.

here is an exaple of put fly , would  you be able to figure out break even, would you be able to calculate BE for the
  engine picked strategy and show show somewhere on the engine pick targets line? with white brigh BE

For a standard (symmetric) Long Put Butterfly, you just move inward from your two outer wings by the exact amount of the debit you paid:   Upper Breakeven = $\text{Highest Strike} - \text{Net Debit Paid}$   Lower Breakeven = $\text{Lowest Strike} + \text{Net Debit Paid}$   Quick NDX ExampleSuppose you buy a 20,050 / 20,000 / 19,950 Put Butterfly (Buy 1x 20,050P, Sell 2x 20,000P, Buy 1x 19,950P) for a $10.00 net debit:Upper Breakeven: $20,050 - 10 = \mathbf{20,040}$Lower Breakeven: $19,950 + 10 = \mathbf{19,960}$As long as NDX expires anywhere between 19,960 and 20,040, the trade finishes in profit.(Note: This shortcut applies to standard butterflies with equal wing widths. If you trade a broken-wing butterfly with unequal wings, the wider side's breakeven shifts based on the extra risk width.)   For a walkthrough of the numbers in action, check out this Butterfly Option Strategy Solved Example. It walks step-by-step through a complete butterfly spread calculation so you can see how the strikes and debit determine the payoff and breakeven points

profit taking:
Yes—the profit-taking mechanics are **virtually identical** for both Put Flies and Call Flies. Mathematically, a Put Butterfly and a Call Butterfly built with the exact same strikes and expiration produce the exact same payoff curve.

The golden rule of butterfly profit-taking is simple: **Never wait for maximum theoretical profit.** Max profit only materializes in the final minutes of expiration if the index pins the exact center strike. In reality, butterflies are best managed by capturing the fast expansion in value as price drifts into your "tent."

#### The 3 Best Profit-Taking Strategies

**1. The "House Money" Scale-Out (Best for 2+ Contracts)**
If you buy multiple contracts, this is the cleanest way to catch a massive pin without risking a reversal:

* **Target 1 (+100% ROI):** Set a resting Limit Order to sell **half** your contracts at **2x your entry debit** (e.g., paid $2.00, sell half at $4.00).
* **The Result:** Your original capital is now 100% back in your account. You can let the remaining contracts ride toward the center strike for a potential 300%–500%+ payout with zero risk of losing money on the trade.

**2. Fixed ROI Targets (Best for Single Contracts)**
Instead of measuring profit as a percentage of *max theoretical width*, measure it as a return on the **debit you paid**:

* **OTM Directional Fly (Cheap Debit):** If you paid a small debit (e.g., 10% of the wing width) aiming for a big move into your center strike, take profits at **+50% to +100% of your debit** once price enters the tent.
* **ATM Neutral Fly (Expensive Debit):** If you placed the fly directly on the current price expecting a flatline, your upside percentage is smaller. Take profits aggressively at **+15% to +30% of your debit** as soon as Theta decays the short strikes.

**3. The Hard Time-Stop (Protecting Against Late-Day Gamma)**
In the final 30–45 minutes of 0DTE, Gamma spikes. A sudden 15-point twitch on NDX can turn a +150% butterfly into a total loss in seconds.

* **The Rule:** Always close your winning fly before the **3:50 PM EST** Market-on-Close (MOC) imbalance hits—unless you are already playing with "house money" from scaling out.

---

#### Quick Cheat Sheet: Put Fly vs. Call Fly Nuances

While the exit rules are the same, there is one subtle market-structure difference to keep in mind:

| Factor | Put Fly (Downside Target) | Call Fly (Upside Target) |
| --- | --- | --- |
| **IV Behavior** | Markets drop fast, which spikes IV. High IV temporarily *depresses* a butterfly's value, so Put Flies often pay out best once the drop **stalls** and IV cools off. | Markets grind up slowly, which crushes IV. Falling IV **boosts** butterfly value, so Call Flies often hit profit targets faster and smoother during a slow melt-up. |
| **Best Exit Trigger** | Price hits your lower GEX/support wall and bounces slightly. | Price drifts steadily into your upper resistance wall as VIX drops. |

If you want to see how a full-time trader applies these exact concepts to 0DTE index setups, check out [This 0DTE SPX Strategy Targets 1200% Average Wins](https://www.youtube.com/watch?v=D5Kg5SkPwRo&vl=en-US), which breaks down identifying daily pin levels with dealer gamma and managing risk-free butterfly exits.
