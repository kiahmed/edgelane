# Simmer Overnight (RelativeQs movers) — implementation spec

**Single source of truth for the overnight-mover pipeline.** Merges the former
`simmer_overnight_llm_spec.md` (LLM catalyst analyzer) and `simmer_overnight_option_b.md`
(Matrix-engine route), adds the multi-day live findings, and specs the drift work
(Phase A built, Phase B planned). Related: `docs/simmer.md` → "Overnight movers",
`docs/simmer_off_hours_catalyst.md`.

Status legend: **BUILT** = shipped & tested · **PLANNED** = specced, not built ·
**PARKED** = explored, not pursued.

---

## 0. What it is

RelativeQs (`edge-relativeq.facades.trade`) is a sibling proprietary scanner that
surfaces the overnight Nasdaq-100 pre-market movers in one board. Simmer imports that
board each morning, and for each mover decides a **premium-selling call** —
`sell_bear_call | sell_bull_put | wait | skip` — from three deterministic legs plus a
grounded LLM catalyst read:

1. **Premium/price engine** (`simmer_premium_tracker.py`) — the toward-move option
   premiums vs their 09:25 baseline (building/holding/fading) and the underlying path
   (extending/holding/retracing). Deterministic. This is the master signal.
2. **Catalyst LLM read** (`simmer_overnight_catalyst.py` + `simmer_llm/`) — *why* it
   moved, deserved vs overreaction, web/social vibe, sustain. An INPUT, never the math.
3. **Combiner** (`simmer_overnight_combiner.py`) — pure fn that folds the LLM read onto
   the premium call. Catalyst can confirm / veto / (in blended mode) promote a wait;
   it never computes a number and never sizes a trade.

Core rules (CLAUDE.md): **never delegate math/decisions to the LLM**; **catalyst never
promotes** a trade the deterministic engine didn't already allow (except the explicit
blended-promote path). Imported RQ tickers are deleted EOD; **the analysis history is
kept** (`simmer_overnight_analysis` rows are never deleted — they are the forward test).

---

## 1. Persistence

- `simmer_overnight` — the lean core row the Overnight tab renders: premium baseline +
  the live premium verdict. Deleted EOD by the RQ reset. Carries an `opp` jsonb
  (migration 0030) with the OPPOSITE (reversal) side's `{side, strikes, baseline,
  latest}`, captured from the SAME chain the toward side fetches (zero extra broker
  calls) → powers the two-sided skew (§5).
- **`simmer_overnight_analysis`** (keyed `(symbol, session_date)`, never deleted — the
  per-day history / forward test):
  - `readings` jsonb — `[{t:"09:25"|"10:00"|"16:00", spot, premiums:{strike:mid}}]` (3/day).
  - `premarket` jsonb — the 09:25 anchor `{spot, gap, premiums}`.
  - `close` jsonb — 16:00 snapshot + `intraday_pct` + the per-candidate scored calls &
    `_right` grades (see §4).
  - `outcome` text — realized `held | faded | extended` (+ `direction_right`).
  - `premium` jsonb — the premium-only verdict snapshot (now carries the two-sided
    `opp_mean_ratio`, `skew_shift`, and `gap_retraced` leading signals, §5).
  - `llm` jsonb — the live provider's catalyst verdict (+ provider/model/tokens/queries).
  - `llm_shadow` jsonb — **RETIRED** (see §3); historical rows retain it.
  - `combiner` jsonb — `{mode, final, llm_only, combiner_blended, premium_reactive,
    decided_at?}` (see §4).

Reading job is a child of `overnight_loop`: 09:25 (baseline + LLM), ~10:00 (reading +
combiner freeze), 16:00 (close reading + outcome + grading). `refresh_analysis` updates
the live premium verdict every loop tick while open.

---

## 2. Config (all DB-held in `simmer_engine_settings`, no restart)

API **keys** stay in `edgelane_market.config`; everything else is a DB section,
re-read right before each run (`simmer_config.refresh_setup()`).

`overnight_llm` section (`simmer_config.overnight_llm()`):

| key | default | notes |
|---|---|---|
| `enabled` | `false` | master switch |
| `provider` / `model` | `openai` / `gpt-6-luna` | live catalyst model |
| `thinking` / `context_size` | `medium` / `medium` | reasoning effort / web_search context |
| `premium_context_to_llm` | `true` | feed the one-line premium trend into call 1 |
| `decision_mode` | `llm_only` | which logged call is `final`: `llm_only` \| `combiner_blended` |
| `shadow_provider` / `shadow_model` | `""` / `""` | **RETIRED 2026-10-20** (was gemini) |

`overnight_drift` section (`simmer_config.overnight_drift()`) — Phase A, see §5:

| key | default | notes |
|---|---|---|
| `enabled` | `true` | off → reactive call mirrors the frozen call |
| `flip_ratio` | `0.12` | toward-move premium must move ≥12% vs baseline to flip a frozen call |
| `require_underlying` | `true` | also require the tape to be retracing/holding, not extending with the thesis |
| `min_premium_conf` | `45` | live premium verdict needs this conviction to override |
| `reclaim_frac` | `0.6` | **leading:** ≥60% of the gap given back intraday = reversal |
| `skew_flip` | `0.10` | **leading:** opposite side building ≥10% more than the toward side |

**Thresholds are calibrated from `simmer_overnight_analysis` outcomes, not hand-fiddled.**
They're graded every day (§4) so we see whether they're right rather than guessing.

---

## 3. Multi-day findings (2026-10-13 … 10-20) and the shadow retirement

Six graded sessions, both models live:

- **Directional hit-rate ≈ coin flip:** `llm_only` ~47% (21/45 graded), `combiner_blended`
  ~46% (17/37). The blend does **not** beat the raw LLM — several days it's worse
  (10/20: llm 4/8 vs combiner 2/5). `decision_mode` stays `llm_only`.
- **Days are regime-driven, not name-driven:** the whole board extends together (10/14,
  10/16) or fades together (10/15 — 8/8 faded). The pre-market call wins when the market
  trends with the gap and loses when it mean-reverts. → the "stuck on the pre-market read"
  problem, confirmed. This is what Phase A targets.
- **The drift signal already exists, unused:** premiums are snapshotted 09:25/10:00/16:00,
  so decay is recorded, but the scored call freezes at 10:00 and the LLM fires once at
  09:25 and is never revisited.
- **LRCX 10/20 (the motivating case):** bear-call at 09:25 (263.37); by 10:00 it popped
  to 265.29 with call premiums inflating — thesis visibly contested — then round-tripped
  to 263.46 (net held, call graded right). The doubt signal sat in the 10:00 reading
  unused.
- **Shadow / second LLM — RETIRED 2026-10-20:** across the 4 days it ran it produced
  **0 disagreements with the live model on 33 names**, and it wasn't running the last 2
  days. Pure cost, zero added signal. `shadow_provider`/`shadow_model` set to `""`.

---

## 4. Scoring / bake-off (BUILT)

The 16:00 close scores EVERY candidate independently into `close`, so we can compare
modes no matter what `decision_mode` is set to — each call is made before the outcome
window:

- `llm_only_call` / `_right` — the catalyst call, frozen 09:25.
- `combiner_blended_call` / `_right` — the premium-gated blend, frozen 10:00.
- `premium_reactive_call` / `_right` — **Phase A**, the reactive call FROZEN at the
  noon checkpoint and graded from the spot AT that freeze (`spot_at`) to the close, so
  it's credited only for the move made after the decision — never the pre-noon move. §5.
- `premium_reactive_live_call` / `_right_nonpredictive` — the last live reactive call
  (post-noon). Logged for observing the path; **never** the reactive score — a late
  flip toward the realized move must not be graded as a pre-outcome decision.
- top-level `direction_right` — the `decision_mode` `final`.

Promotion is decided by these grades, not by argument: the reactive call becomes the
user-facing default only if it out-scores the frozen ones over the forward test.

---

## 5. Phase A — premium-is-master drift override (BUILT)

**Problem:** the scored call freezes at 10:00 for bake-off fairness, which is exactly
what leaves it stuck on the pre-market read when the tape turns intraday.

**Fix:** a SEPARATE, never-frozen **reactive call** recomputed every refresh tick from
the live premium verdict, while the frozen `final` is left untouched for the bake-off.
Premium is the master signal — when it materially contradicts the frozen call it
cancels the stale catalyst / pre-market / 09:25-LLM read.

`reactive_call(frozen, live_premium, drift_cfg)` (pure fn, `simmer_overnight_combiner.py`):

- live premium still names the **same side** → **hold** the frozen call (`frozen_hold`).
- live premium **materially** flips to the **opposite** side — drift `|mean_ratio-1| ≥
  flip_ratio`, `confidence ≥ min_premium_conf`, and (if `require_underlying`) the tape
  retracing/holding → **flip** to the tape (`premium_override`).
- live premium stopped backing the thesis (went wait/skip, or opposite but not yet
  material) → **stand down** to `wait` (`premium_drift_standdown`) — don't hold a decaying
  call, don't chase a wiggle.

Wired in `refresh_combiner`: the live reactive call is recomputed every tick (frozen
combiner rows included; the frozen `final`/`decided_at` are preserved, writes only on an
actual change — no churn). The **scored** reactive call freezes at a **noon checkpoint**
(`reactive_lock`) — later than the combiner's 10:00 lock so it gets the morning to
react, but well before the close so its grade carries no lookahead. The live call's path
is kept in `combiner.premium_reactive_history` — appended ONLY on a change (a handful of
entries/day, capped at 12), non-predictive, for observability and the future UI's
always-live call. Graded at close: `premium_reactive_call`/`_right` (the noon freeze)
plus a labelled-non-predictive `premium_reactive_live_*`.

**Leading signals (so it isn't late).** Toward-side premium magnitude is a *confirming*
signal — it lags the move. Two leading inputs, both free from the chain already fetched,
let the override react *before* the toward premium deflates:

- **Layer 1 — price reclaim (`gap_retraced`).** Fraction of the overnight gap the
  underlying has given back intraday. Price reclaiming the gap is the fastest honest
  reversal tell; `reclaim_frac` (0.6) trips the flip/stand-down.
- **Layer 2 — two-sided skew (`skew_shift`).** We now snapshot BOTH sides from the same
  chain and compare the opposite (reversal) side building vs the toward side fading. A
  debunk shows up first as the opposite side bid up *before* the toward side deflates;
  `skew_flip` (0.10) trips it. Computed on EVERY analysis, not just on a reversal.

`reactive_call` flips to the opposite side when the live verdict names it AND (toward
magnitude **or** a leading signal) clears the bar; it **stands down early** the moment a
leading signal fires even while the verdict still names the frozen side — the fix for
"by the time it reacts it's too late." On a violent reversal the premium verdict yields
`skip`, so the reactive call stands down (`wait`) rather than selling the opposite side
into the repricing; a confident opposite flip needs the reversal to settle (premium
crushing while the level holds).

**Still only reacts to the market's read, not the news itself** — the news-triggered LLM
recall is Phase B. And if a reversal keeps the toward premium fat (a vol spike) with no
price reclaim or skew tip, it stands down rather than flips: premium/price must actually
move, not just the headline.

**Tests:** `test_overnight_combiner.py` (pure-fn edges) and `test_overnight_catalyst.py`
(`test_premium_drift_simulation_reactive_tracks_the_tape` drives a full intraday premium
path: confirm→mild-drift→material-flip→re-commit, asserting the reactive call reacts at
each step while the frozen `final` never moves).

---

## 5b. One verdict everywhere (card + alert)

The Overnight card shows a SINGLE reconciled call — `simmer_overnight_combiner.reconcile()`
folds the premium/price read, the catalyst read, and the intraday drift override into
one `call` + the ordered `steps` that produced it (setup → premium → catalyst →
intraday; the intraday override is the final call). No second verdict, no llm_only↔
combiner toggle (they resolved to the same call). The internal bake-off candidates stay
in `simmer_overnight_analysis` for grading — not user-facing.

Once the open has produced a running decision (`verdict.live`), that IS the reconciled
call, and the **in-app alert** reads the same one. See `docs/simmer.md` → "One owner, one
memory" for the decision memory and the alert rules. In short: an unchanged call never
re-pops after you acknowledge it; a **confirmed change always does**, replacing the old
alert. The confirm timers belong to the engine and are stored with the decision; the alert
has no timer or daily limit of its own. Failed reads touch nothing. Per-user opt-out
(`notify_overnight`) is unchanged.

## 5c. Daily lifecycle (import / analysis / reset)

- **07:00 ET — import + baseline + RQ crowd.** `_should_import` opens at 07:00 (quotes
  are the prior close pre-open), front-loading the board so it's ready before the open.
  The **day's first import first clears yesterday's RQ list** (`reset_rq_end_of_day`,
  analysis preserved) — gated by `_new_day_reset_action(today_rows)`: `[]` → reset, rows
  present (restart) → skip, **`None` (read error) → do nothing** (never wipe a live board).
- **~09:20 — near-open re-import.** RelativeQs grows its board through the morning, so one
  idempotent pass near 09:20 catches names added after 07:00 (run_import skips the rest).
- **09:25 — LLM catalyst starts** (`_should_catalyst` floor; an LLM read before the open
  is pointless). No 10:30 ceiling: a **late start** (backend up mid-session) still imports
  and analyzes directly; the loop winds the catalyst down on run_catalyst's `complete`.
- **Late reads are non-predictive.** The LLM read is stamped `llm.at`; a read after ~09:45
  (late start) has its `llm_only`/`combiner_blended` close grades set to `None` + `late_llm`
  so it never contaminates the bake-off as a pre-open call (the reactive candidate is
  already graded from its own `spot_at`).
- **After 16:00 — items stay.** No EOD reset; RQ items remain on the watchlist (market
  closed → nothing analyzes them). They're cleared by the next morning's first import.

## 6. Phase B — premium-triggered LLM recall (BUILT, default OFF)

A second, targeted catalyst call — **only when the premiums say the story changed**, so
the LLM can re-read the "why" (is the market treating it as an overreaction, is social
turning) against the new tape. `simmer_overnight_catalyst.run_recall()`, wired into the
loop after the combiner/alerts, gated by `overnight_llm.recall_enabled` (default **false**
— it's a paid call).

- **Trigger (`_recall_target`, pure):** fire a recall only when Phase A drove the
  reconciled call to the OPPOSITE committed side of the 09:25 read (`premium_reactive`
  `source == "premium_override"` and the call contradicts `llm.call`). De-duped by an
  `llm_recall.for_call` marker so a standing override never re-spends; capped at
  `recall_cap` (2) per name per session. Calm day = 0 recalls.
- **Premium stays master.** Phase A already moved the call on premium alone; the recall
  only **annotates** the catalyst reasoning (why_moved / deserved / sentiment / sustain)
  and is surfaced in the card (route merges `llm_recall` over the stale `llm`; a
  `↻ re-checked` chip shows it). It never overrides the reconciled call.
- **Input:** a recall-flavoured grounded-read context stating the tape has reversed
  against the 09:25 read, with the premium engine's live words + gap-retraced. Reuses the
  existing two-call adapter; no new provider.
- **Cost:** ≤ `recall_cap` successful calls on the minority of names that genuinely
  reverse. A recall that keeps FAILING persists nothing (its dedup never sets), so it is
  separately **attempt-capped** (`_MAX_RECALL_ATTEMPTS`, 3, in memory per session/name/
  target) — otherwise a broken provider would re-pay every tick while the reversal holds.
- Persisted to `simmer_overnight_analysis.llm_recall` (migration **0031** — required, or
  the upsert fails PGRST204 and silently drops).

## 6b. Provider reliability (OpenAI rate limits)

Grounded `web_search` reads are ~30K input tokens each and take ~26–30s. A burst of 9
names tripped OpenAI's per-minute **token** limit — the old adapter didn't check the HTTP
status, so a 429/402 was parsed as an empty read and **silently swallowed** (no log, no
retry), leaving 2/9 names analyzed on 2026-10-22. Fixes:
- **`openai._post`** now checks status: retries **429/5xx** up to `_MAX_RETRIES` (3) with
  exponential backoff + jitter, honoring **`Retry-After`** (OpenAI's guidance); a **402**
  (quota/credit) or 401/403 is logged loudly and **not** retried; timeout raised to 90s.
- **Loop-safety** (the LLM pass runs INLINE in `overnight_loop` before readings/refresh/
  alerts): a single backoff/`Retry-After` is capped at `_MAX_RETRY_WAIT` (30s) — anything
  longer gives up this tick (the per-name attempt cap retries next tick); only
  **connect-type** errors are retried, a **read timeout** returns None (it may already be
  billed, and retrying would block); and `run_catalyst`/`run_recall` carry a wall-clock
  budget `overnight_llm.call_budget_sec` (480s) — once elapsed they stop starting new
  names and resume next tick, so worst-case retries can't starve the 10:00/16:00 readings
  or the alert fan-out.
- **`overnight_llm.call_spacing_sec`** (3) spaces successive grounded reads in
  `run_catalyst`/`run_recall` so the burst stays under the token-per-minute limit.
Separately, the Gemini **news** path is out of prepaid credit (HTTP 402) — a billing
top-up, unrelated to the overnight catalyst (which is OpenAI).

---

## 7. Option B — Matrix engine as strategy selector (PARKED)

Explored 2026-10-12. Hand an RQ ticker's live chain to Matrix's
`compute_engine_output(symbol, spot, chain, expiration, dte)` and let its calibrated
composite pick the structure + strikes + a quality score. Feasible (Matrix is not
index-locked; it estimates expected-move from the ATM straddle), and **complementary**,
not redundant: the premium read answers *is now the time* (holding/fading); Matrix
answers *what's the best structure and how good*.

Not pursued yet. Caveats to validate first: single-name GEX/walls are noisier than the
SPX/NDX books Matrix was tuned on; dealer bias can lag an overnight news gap (pass the
gap+premium direction in rather than trust Matrix's own bias day one); market-hours only
(the 09:25 baseline is pre-open). If built: a thin adapter in `simmer_overnight.py`
behind an `OVERNIGHT_ANALYZER = premium | matrix | both` flag, defaulting to `premium`.

---

## 8. Non-goals / constraints

No per-minute premium recording (3 readings/day). No LLM-computed numbers. No catalyst
promoting a trade the engine disallows (outside blended-promote). No framework
dependency (thin adapter, mirrors reflex's gemini/openai split). Thresholds live in the
DB and are graded, never hardcoded guesses.

---

## 9. Enhancement 2026-12-18 — consistency grade, market bias, paper-account views

**Goal.** Out of the RQ movers, pick out the ones whose premiums and price agree and hold
steady, and get premium out of those for the day — not the ones the engine flips back
and forth on. Path B keeps every RQ name; this only adds a grade, an optional market
bias, and ways to see what each would have done in the paper account.

### 9.1 Consistency grade (A / B / C), live, system-wide

The engine's own confirmed decision is the unit — no second premium analysis. The
running decision (`verdict.live`) now also counts, from the open:

| Field | Meaning |
|---|---|
| `flips` | confirmed changes AWAY from a sell call (stand-down or reversal). wait↔skip and the first commitment (wait → sell) don't count. |
| `wobbles` | near-flips: while holding a sell call the engine started leaning another way but it never confirmed. |
| `side.best` | the stock's best price for the current sell call since it was made (highest for a bull put, lowest for a bear call). |
| `giveback_since` | when the stock first gave back half of that best move (move of at least 0.5%); cleared when it recovers. |

Grade, recomputed every check (`verdict.live.grade`):

| Grade | Rule |
|---|---|
| — | no sell call (wait / skip) |
| **C** | 2+ flips today — it doesn't know where it's going |
| **new** | the call is under 15 min old, or it is before 10:00 (gap direction often turns around 10) |
| **B** | 1 flip, or a near-flip, or the stock gave back half its move |
| **A** | none of the above: the call held, premium and price stayed with it |

The grade is shown on the card, carried on every Path B alert, and stamped on every
paper trade (grade when opened → grade when closed). It does **not** block or close
trades on its own; trades happen as they do today. Every confirmed call change is also
written to `simmer_overnight_calls` (a few rows per name per day), kept 90 days.

### 9.2 Market bias (per user, per day) — revised 2026-12-19

Settings → **Market bias today**: a toggle, then **Auto** or **Manual**.

- **Auto** (the default when the toggle is turned on) reads a live source, picked by the
  user: **RQ breadth** (default — RelativeQs's share of Nasdaq-100 names up vs yesterday's
  close; ≥60% bullish, ≤40% bearish, else neutral) or **Matrix** — the bias Matrix shows on
  SPX: in levels mode (production) the level engine's combined bias, otherwise its SPX
  GEX label; same five labels; Matrix code is only read. Nasdaq participation comes from
  RQ, so no NDX read. Auto acts on a **settled** reading:
  a new label counts only once it has held 15 min, until then the last settled one stays
  (the day's first reading counts at once). No fresh reading for 20 min → no bias.
- **Manual** — pick bullish / mild bullish / neutral / mild bearish / bearish. On with
  nothing picked = no bias (it does not fall back to neutral).

Stored per user per trading day (`simmer_market_bias`); the next day has no row, so it
starts off. It acts only **from 10:00 ET**, only for that user (their alerts and the
"with bias" view of their paper account; the shared engine call and card don't change):

| | Auto | Manual |
|---|---|---|
| New entry against the bias (mild counts as against) | held back as wait; goes in later if the bias turns neutral or its way while the call still stands | same |
| Call already held against the bias | kept — the engine's normal exit | closed once the stock gave back half its best move and that held 3 min; kept out while the give-back lasts |
| Neutral, off, nothing picked, before 10:00 | no effect | no effect |

Calls with the bias are never touched. "Against": a bear call on a bullish reading, a
bull put on a bearish one. The bias on its own never closes a trade.

Why these rules (replays in `market/backend/tests/research/`):
- Friday 2026-12-18 replayed under a bias that changes after 6, 3 and 20 min: the first
  version (live reading, early close on any bias) churned 22 trades / 44 alerts vs 9 / 18
  with none; blocking entries only, on a settled reading, stayed at 8–9 trades.
- The early close paid only when the bias was right and steady (+$99, mostly MU), so it
  stays manual-only; Auto readings move too much for it.
- 369 RQ mover-days (Nov 2 – Dec 18), gap-direction call held to the close, as the share
  that closed on the call's side / average move for the call:

  | Entry from | No filter | QQQ price direction | RQ breadth |
  |---|---|---|---|
  | 09:30 | 54%, +0.31% | 57%, +0.51% | 55%, +0.44% |
  | 10:00 | 53%, +0.29% | 54%, +0.43% | 55%, +0.47% |
  | 10:30 | 52%, +0.07% | 54%, +0.12% | 54%, +0.21% |

  Entering earlier matters far more than the filter; breadth and QQQ price are about
  even (≈0.1% apart, inside the noise), both a small, steady gain over none — hence
  10:00, and breadth as the default source. 3-min samples were no better than 5-min.
  Matrix couldn't be replayed (it keeps no history); `market_directions` (§9.5) now
  records it next to breadth for a head-to-head.

### 9.3 Paper account: variants and debit shadow trades

- Every paper position is recorded in two **variants**: `base` (the engine call, no
  bias) and `bias` (the user's bias applied). With no bias set they are identical.
- Each credit spread gets a **debit shadow**: a bull put also buys a bull call debit
  spread, a bear call also buys a bear put — same direction, same width, the strike
  nearest the money bought, opened and closed at the same moments. Shadows never touch
  the credit balance.
- Performance tab: a **Strategy** dropdown next to the calendar (Credit / Debit / All)
  and a **With market bias** checkbox, shown once the user has set a bias on any day,
  checked by default. Unchecked shows what the same days did without the bias; days
  with no bias are the same either way. Trades from before this change were copied
  into the bias view once, so each view is a plain filter.
- A debit shadow opens with its credit (retried for up to 15 min if it can't be
  priced), only while paper trading is on.
- The 07:00 roll-off keeps 90 days and folds older trades into the account per
  strategy and variant (`carried_by`), so every view's balance stays exact.

### 9.4 Not in this change

Waiting for an A before entering, and closing on a lost A without a bias — both
deliberately left off; the grade on every paper trade will show whether they would pay.
Breadth (or Matrix) acting on the engine's call itself, for everyone — not until
`market_directions` has enough days to compare the two.

### 9.5 Market direction readings and bias records (2026-12-19)

- `market_directions` (90 days, both sources mixed): **matrix** — a row on each label change
  and at least every 5 min (label, score, SPX — so a restart rebuilds the same settled
  reading); **rq_breadth** — one row every 5 min while the
  market is open (share of names up, share of index weight up, up / down / measured
  counts, broad / mixed / narrow, and the label). Fetched from RelativeQs's
  `/api/prediction` with the same token as the morning movers pull — Simmer never
  computes breadth itself. Recorded for everyone; used only by users on Auto.
- Every Path B alert carries the bias in effect when it fired (label, auto / manual,
  source) — exits and waits included. Alerts are still cleared at 07:00.
- Every paper trade (credit and debit, both views) keeps the bias at entry and at exit
  (only while it is in effect — from 10:00; earlier stays blank),
  auto / manual, the source, and — on Auto — how many times the settled reading changed
  that day before it opened. Rolls off with the trade at 90 days.
- Code: `app/simmer_market_direction.py` (readings, settle rule, restart rebuild from
  today's rows), `combiner.biased_call` (the rule), `simmer_watcher.resolve_bias`.


## 10. Live trading (2026-12-19)

One live account per user (or none), tested before it trades. Paper trading is unchanged
and keeps running; live copies it.

### 10.1 What goes live

- **Which trades:** the user's settings decide, same as paper. Market bias switched on
  today (`simmer_market_bias.enabled`) → the paper trades of the `bias` view; off → the
  `base` view. Credit spreads only; the debit shadows stay paper.
- **Size:** 1 contract. Paper off → no new paper trades → no new live trades.
- **Entry:** a paper credit open of the chosen view, at most `MIRROR_WINDOW_SEC` (5 min)
  old, becomes one 2-leg LIMIT order at the paper credit less 1¢ (rounded down). The
  `simmer_live_orders` row is claimed first (unique per paper trade), so a retry never
  sends twice. Not filled in `ENTRY_WAIT_SEC` (3 min), or the paper trade closed first →
  cancelled → `not_filled`. A refused entry is `failed`, not retried.
- **Exit:** when the paper trade closes (exit, flip, 3:55 close) — or from 3:55 regardless
  — one 2-leg LIMIT at the paper exit price plus 1¢ (rounded up); not filled in 60 s →
  cancel, and once the broker confirms the cancel, re-send 5¢ higher; MARKET after 3
  raises and from 3 min before the session close (15:57; 12:57 on a half day). Only one
  order per position is ever working. A failed send retries every tick.
- **One send at a time, each with its own id.** Before any order goes out, a fresh
  `send_id` (UUID) is saved on the row — no save, no send. It goes to the broker as the
  Tradier tag (`sim` + 24 hex) or SnapTrade `client_order_id`, and is cleared once the
  broker's answer is saved. While a `send_id` is set nothing else is sent for that
  position: it is looked up first. Found → adopted. Listed as absent after the wait (3 min
  entry, 60 s exit) → entry `failed` / exit sent again under a new id (Tradier only — its
  order list keeps tags). SnapTrade's order records carry no `client_order_id`, so a
  SnapTrade send with no clear answer is never proven absent: held, operator emailed. A
  list that can't be read is never "absent" either. So a timed-out exit can never be sent
  twice. Errors on our side before anything is sent (bad payload, no account) are
  definite refusals. A refused exit waits 60 s before the next send. Cancels go at most
  once a minute per order. Nothing is sent on a market holiday.
- **Never a contract the account already holds:** before an entry the account's option
  positions are read; if either leg is already held (e.g. a Reflex position on the same
  E*TRADE account) the entry is skipped (`failed`, "skipped: …"). Positions unreadable →
  no entry. Simmer only ever cancels or closes its own orders.
- **SnapTrade accounts** are listed per connection (`list_connection_accounts`, investment accounts only — the all-accounts call answers 410 Gone).
- **SnapTrade sends** are matched in its order list (last 24 h) by their exact legs, placed
  at/after the send (its records carry no client id).
- **After the close nothing is sent** — only reads. An order from an earlier session that is
  no longer in the broker's list is settled from the account's positions: short leg still
  held → it didn't fill (DAY order) and the exit is re-sent; gone → filled (price unknown,
  operator emailed).
- **Master switch `SIMMER_LIVE_ORDERS` is off unless the config says `true`** (a missing key
  never trades). Manual connection tests: one per user per 15 s (429 otherwise); the
  SnapTrade account list is cached 30 s (the test and a return from sign-in read it fresh).
- **A key with an open live position can't be deleted** (DB trigger on `broker_configs`, so
  also from Matrix's list, and also a user's own account deletion, which cascades into
  `broker_configs`); deleting any other key turns off a Simmer live pick on it.
- **One live spread per name:** a paper trade isn't copied while the user still has a
  working live order on that symbol (so switching the bias view mid-day can't stack two). A
  paper trade that waited on that (a flip) gets its 5-minute window counted from when the
  old live spread closed. The view mirrored is the paper engine's own bias reading (a bias
  turned on with nothing picked = the base view).
- **Operator email, once per order:** an entry or exit still unsettled after 10 min, an
  exit that couldn't be sent 6 times, or a position whose account can't be reached any
  more (credentials deleted). Existing positions always close through the account they
  were opened on, even if its admin is removed.
- **Cadence:** entries in the overnight loop right after the paper pass; fills, cancels
  and re-pricing in a 20 s live loop (`simmer_live.live_loop`, started even with the
  overnight feature off), serialized by one lock.
- `SIMMER_LIVE_ORDERS=false` stops new entries at once; open positions still close.

### 10.2 Accounts

| Target | Source | Who |
|---|---|---|
| `house` | the backend's Tradier token (the owner's account) | `SIMMER_ADMIN_USER_IDS` only |
| `tradier` | the user's `broker_configs` row (key/secret, encrypted). Added from Simmer as inactive and `simmer_only`; `get_broker_secret`'s default lookup never falls back to a `simmer_only` row (only one the user explicitly made active in Matrix), so Matrix/Torque don't pick it up by accident | the user |
| `snaptrade` | an account in the user's SnapTrade connections | the user |
| `webull` | `broker_configs` | selectable; test fails — no live Webull orders yet (the client can't read or cancel orders) |

SnapTrade: the same app as Reflex (`SNAPTRADE_CLIENT_ID` / `SNAPTRADE_CONSUMER_KEY`). For
the owner, Reflex's SnapTrade user (id + secret) is copied once into `snaptrade_users`
(secret encrypted at rest, Vault key `edgelane_broker_key`; read only via the
service-role RPC `get_snaptrade_user`) — so the E*TRADE linked in Reflex appears with no
new connection. A user with no SnapTrade user gets one on "Connect another broker",
registered as `simmer-<uid>` (Reflex re-registers, deleting the old user, when its own id
already exists; the prefix keeps the two apart). Simmer never deletes a SnapTrade user,
removes a connection or resets a secret. Spreads go through SnapTrade's multi-leg order
(`place_mleg_order`, preview `get_option_impact`), untested on E*TRADE until the first
green test.

### 10.3 Test connection

The broker checks a far out-of-the-money SPY put credit spread (~7% below, next expiry ≥2
days, 0.05 credit) — Tradier `preview=true`, SnapTrade option impact; nothing is placed.
`ok` → live orders may go. Market closed → `waiting`, re-run by the live pass while the session is open (from
9:31), at most every 5 min.
Anything else → `failed` with the broker's reason. A new pick starts `untested`.

### 10.4 Records

`simmer_live_accounts` (the pick and its test), `simmer_live_orders` (every live order:
limits, fills, re-pricing steps, P&L = (credit − exit) × 100, errors; kept, no roll-off;
`paper_trade_id` set null if its paper trade rolls off), `snaptrade_users`. Migration
`0052_simmer_live.sql`.

### 10.5 Known limits

- Reflex trades the same E*TRADE account through the same SnapTrade user. Simmer only
  touches its own orders and its own spreads; two writers have not been tested together.
- Webull live orders, partial fills (1 contract), and orders placed while the backend is
  down (an entry whose send timed out is marked `failed`; check the broker).

