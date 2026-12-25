# Simmer — Path B spec: overnight movers (RelativeQs), paper and live trading

**One of two Simmer specs.** This one holds **Path B**: the system-wide overnight-movers
engine (RelativeQs import → premium tracking + LLM catalyst read → one call per name),
its market bias, the paper account and live trading. The shared Simmer platform (auth,
data model, API, frontend, deploy, config, events) and **Path A** are in
**`docs/simmer_path_a_spec.md`**. How to run it: **`docs/simmer_operating_manual.html`**.

Merged 2026-12-20 from: `simmer_path_b_spec.md`, the "Overnight movers"
section of `simmer.md`, `simmer_overnight_llm_spec.md` and `simmer_overnight_option_b.md`
(both already redirects). All removed; their history is in git.

Naming: "Phase A / Phase B" in §5–§6 are Path B's own drift-override phases — not
Path A / Path B.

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

## C. The pipeline contract (original design, 2026-10-11)

**Status: built.** The original implementation contract (brief approved 2026-10-11),
kept as the design record. Where later sections differ, they win — notably the import
now starts at **07:00** (§5c), the LLM read is OpenAI (§2), and the roster mirrors
RelativeQs until the open (§C9).

### What it does

Right before the open, import the overnight's biggest movers from the sibling
**RelativeQs** app into each opted-in user's watchlist for the next expiry,
research *why* each moved, then — once the market opens — watch how the options
premiums on those names behave versus last night's close and collapse all of it
into **ONE decision per name: sell this credit side / wait / skip**, shown in a
new "Overnight" tab on the expanded card.

**Decision-first, not a dashboard.** The premium sampling and smoothing run under
the hood; the card surfaces the call, the one-line thesis, and two supporting
lines — never EMA numbers or a minute-by-minute readout the user has to assemble.

### C1. Data source — RelativeQs `/api/premarket`

- Sibling repo `../RelativeQs` (Nasdaq-100 overnight board). The source of truth
  is **`GET {base}/api/premarket`**, which is **unauthenticated today** — the
  RelativeQs UI calls it with no token (`src/services/marketApi.ts`); only its
  Pro routes use a Supabase bearer.
- Response carries a `movers[]` array (`backend/app/core/premarket.py`). Per
  mover Simmer consumes: `symbol`, `gap` (signed overnight fractional move, e.g.
  `-0.06` = −6%), `dir` (`up`/`down`), `sector`, `crowd`
  (`sector_wide`/`lone`/`mixed`, or `with_market`/`against_market`), `vs_tape`,
  `sustain`. **`crowd` is the peer-confirmation signal** (sector-wide =
  systemic/durable; lone = idiosyncratic/revert-prone), so Simmer does NOT
  recompute peers — it reads RelativeQs's.
- **Config:** the base URL lives in `public.app_config` under key
  `relativeqs_api_base` (non-sensitive; service-role read, same posture as the
  existing `api_base` row). No token today. The client
  (`app/simmer_relativeqs.py`) accepts an **optional** bearer so a future
  lockdown is a one-line change here.
- **RelativeQs-repo checklist (NOT EdgeLane's work):** `/api/premarket` is open —
  add a checklist item in the RelativeQs repo to require a token / allow-listed
  caller later. EdgeLane's client already sends one when configured.

### C2. Config + schema changes

- `app_config`: new row `relativeqs_api_base`.
- `config.py` Settings: `relativeqs_overnight_enabled` (master kill-switch,
  default true). The fetch time is fixed at **09:25 ET** in code, not a knob.
- `simmer_settings` (per-user) — migration adds two booleans:
  - `import_rq_overnight boolean default false` — **toggle 1**, "Import
    RelativeQs Overnight Moves".
  - `overnight_analyze_all boolean default true` — **toggle 2**, "Run overnight
    analysis on my overnight-mover watchlist names". Scope is the **intersection**
    of the user's active watchlist and today's RQ board — a watched name that
    *also* gapped overnight — NOT the whole watchlist (a name that didn't move has
    no baseline, thesis, or move to analyze). It attaches the same read-only
    overnight overlay to a name the user already watches; it never imports a new
    name and never touches the 10-gate readiness score. **Default ON** (migration
    0027): the analysis depends on the frozen 09:25 baseline, so enabling it
    mid-day would be pointless — it must be on before the open to be useful.
    Backend default-ON is authoritative — `users_with_overnight_analyze_all()`
    returns the watchlist universe minus explicit opt-outs, so a user with no
    `simmer_settings` row is still ON — with the column default/backfill in 0027
    only keeping the UI checkbox in sync.
- `simmer_watchlist`: migration adds `source text not null default 'user'`
  (`'user'` | `'rq'`) — drives the **(RQ)** badge. Overnight metadata lives in
  the existing `overrides` jsonb under an `overnight` key
  (`{gap, dir, crowd, imported_at, thesis}`).
- New table `public.simmer_overnight` — shared, multi-container analyzer state,
  keyed **user-agnostic** `(symbol, expiration, session_date)` so one analysis
  serves every user watching that name (the readiness math is already
  user-agnostic). Columns: `symbol`, `expiration`, `session_date`, `dir`, `gap`,
  `crowd`, `thesis`, `strikes` jsonb (chosen strikes toward the move), `baseline`
  jsonb (frozen last-night-close premiums+OI per strike, set once at 9:25),
  `latest` jsonb (most recent live premiums+volume per strike), `verdict` jsonb
  (`{call, premium_trend, underlying_trend, confidence, reasons}`), `created_at`,
  `updated_at`. RLS on, no policies (service-role; the UI reads it via a backend
  route, never directly). Seeded by `make db-setup` migration, next free number.

### C3. The 09:25 ET pre-open import job

A time-gated branch in `simmer_watcher.simmer_loop` (mirrors the existing
market-open gating), firing **once per session at 09:25 America/New_York**:

1. Fetch via `simmer_relativeqs.fetch_movers()`.
2. Keep movers with **|gap| ≥ 0.02 (2%)** that are **Simmer-eligible**
   (`ticker_rule(sym)["eligible"]` and not in `blocked_tickers()`).
3. Resolve the **next available expiry** (existing `choose_expiration`).
4. For each eligible (symbol, expiry), ensure a `simmer_overnight` row exists and
   run the thesis + baseline step (§4–5) **first** — user-agnostic, computed once,
   before any per-user write. A name with no usable baseline is dropped (not
   imported, not analyzed).
5. **Toggle 1 (import)** — for each user with `import_rq_overnight = true`, upsert
   `simmer_watchlist (user_id, symbol, expiration)` with `source='rq'` and the
   `overrides.overnight` overlay (adds the name if new).
   - **Override, not skip:** if a row already exists for that (user, symbol),
     **UPDATE** it — merge *only* the `overnight` overlay, leaving the user's
     pinned expiry / active flag / `source='user'` untouched — so an existing name
     is refreshed with last night's news, never left stale and never hijacked.
6. **Toggle 2 (analyze intersection)** — for each user with
   `overnight_analyze_all` on (default) who did *not* opt into toggle 1, attach the
   same non-destructive `overrides.overnight` overlay **only** to movers the user
   **already watches** (watchlist ∩ board). Never adds a name; the shared
   `simmer_overnight` row from step 4 is what lights up the Overnight tab.

Fetch failures are best-effort (logged; no import that session) — never block the
sweep. Honors `setup_loaded()` fail-closed like the rest of the watcher.

### C3b. Live quotes only (2026-12-22, owner's rule)

Production ran on Yahoo until 2026-12-22: its option quotes are ~15 minutes delayed and
carry no quote time, so calls, paper prices and live limits were off. Now:

- **One shared Tradier reader** (`simmer_data_provider.TradierDataProvider`): the sweep, this
  engine, paper and live exits read the same instance (10 s cache, one fetch per ticker). Since 2026-12-23 it reads
  through the watcher all of Simmer shares (§11).
  This engine, paper and live always use it, whatever `SIMMER_DATA_PROVIDER` says.
- **Every option quote is dated** (`quote_at` = the older of Tradier's `bid_date` /
  `ask_date`). *Live* = quoted, and the stock traded, since today's 09:30 ET.
- **No option premiums before the open.** 07:00–09:30 is the movers list (dir, gap, crowd)
  and the 09:25 news read only; names show as pending.
- **Option data counts from 09:33** (owner, 2026-12-22): three minutes for the chains to
  re-quote. The first live batch is the baseline
  (`simmer_overnight.live_baseline_at`, migration 0058), and the full analysis runs from it
  and is measured against it all day. A name with no live quotes by 10:30 sits the day out.
- **The first sell call waits like every other one:** the day opens on `wait`, and a side
  must hold the entry window (`flip_confirm_sec`, ~9 min), so the earliest entry is ~09:42.
  Before, the first read of the day was traded at once.
- **The readiness sweep** follows the same rule in session: first pass at 09:33, and a chain
  is scored only once half of it is re-quoted (`LIVE_CHAIN_MIN_SHARE`), from those quotes.
- Paper opens and closes, and live exits, are priced from live quotes only. No live quote →
  no trade, retried next tick.

### C4. Overnight thesis — "why it moved"

- At 9:25 the market is closed → chain quotes are last-night close. Run one
  research pass per imported name: `app/simmer_overnight.py::research_thesis(sym,
  gap, dir)` → a **one-line** cause via **Gemini with Google-Search grounding**
  (real web), falling back to summarizing the overnight Finnhub/Alpaca
  company-news we already pull. Stored on `simmer_overnight.thesis` and mirrored
  into `overrides.overnight.thesis`.
- **Social (X/Reddit/StockTwits) is out of v1** — a later source behind the same
  `research_thesis` seam; grounded web + our news carries most of the signal.
- Gemini stays **prose-only** (Simmer rule): the thesis is narrative; it never
  feeds scoring.

### C5. The premium-decision analyzer (standalone routine)

New module `app/simmer_premium_tracker.py` — takes `(baseline, live samples, dir,
crowd, thesis)` → a verdict. Invoked by a **dedicated loop** (`overnight_loop`)
that runs the import once at 09:25 and refreshes verdicts every ~3 min after the
open. It is a **separate pluggable**: it writes only `simmer_overnight` + the
read-only watchlist overlay and never participates in the regular sweep's 10-gate
scoring or model data. (Whether a premium-trend signal should later feed a sweep
gate is a deliberately deferred exploration, not part of this.)

- **Strikes:** pick a few strikes **toward the move** off the last-night chain —
  `dir=down` → the call strikes that become sellable **above** the new level (and
  the OTM puts below for the deflation read); `dir=up` → OTM **calls above**.
  Reuse the engine's strike picker / `strike_profiles`; store in
  `simmer_overnight.strikes`.
- **Baseline:** the first live batch from 09:33 (§C3b), written once, never overwritten.
- **Live:** after the open, re-fetch the **same strikes** → `simmer_overnight.latest`
  (premium + volume per strike); per strike `ratio = premium_now /
  premium_baseline`.
- **Cadence (under the hood):** normal sweep cadence, tightened to ~1-min for the
  first ~30 min after open; recompute the verdict each sample. Nothing per-sample
  is surfaced — only the current verdict.
- **Classification (internal):** smooth each strike's ratio (short EMA) and
  classify premium as **holding / building / fading** (slope with a dead-band),
  confirmed by volume (premium↑ + volume↑ = conviction; premium↑ + volume thin =
  weak). Track the underlying separately: holding the gap level vs retracing.
- **Verdict (the only thing surfaced):** `{call, premium_trend, underlying_trend,
  confidence, reasons[]}`, `call ∈ {sell_bear_call, sell_bull_put, wait, skip}`.
  Heuristic mapping — **never auto-promotes**, only flags a side the deterministic
  engine has already built & gated (Simmer's "catalyst never promotes" rule):
  - down move + confirmed bad news + premiums holding/building + sector-wide →
    **sell_bear_call** above the new level.
  - underlying holding + premiums fading + not violently rebounding →
    **sell_bull_put** (IV-crush / time-decay) once gates clear.
  - premiums collapsing fast / move reversing / news debunked → **skip** (fade).
  - mixed / too early → **wait**.
- **Calibration:** every verdict snapshot is logged (reuse the
  `settings_fingerprint` + outcomes posture) so the heuristic can be validated
  and tuned. It is explicitly unproven on day one — ship it labeled.

### C6. Backend read surface + the "Overnight" card tab

- New state block: **`GET /simmer/state/{symbol}?block=overnight`** →
  `{thesis, verdict, baseline, latest, strikes, dir, crowd, as_of}` from
  `simmer_overnight` (503 until `setup_loaded()`, like the other scoring routes).
- Frontend (SvelteKit expanded card): a second **"Overnight"** tab that **lights
  up only when** a `simmer_overnight` row exists for the name, showing
  decision-first:
  1. **The call** — sell bear-call / sell bull-put / wait / skip + confidence.
  2. **Thesis** — one line.
  3. **Two supporting lines** — premium trend (holding/building/fading) and peer
     context (sector-wide/lone).
  4. Optional **collapsible** drill-down: the baseline-vs-live premium tables,
     collapsed by default — not the headline.
- Settings tab: the two toggles, between RISK PRESET and NOTIFICATIONS.
- Watchlist: **(RQ)** badge on `source='rq'` rows.

### C7. Phasing

1. RQ client + `app_config`/`config` + 9:25 import + toggle 1 + `source` badge +
   override-not-skip.
2. Thesis (grounded Gemini) + `simmer_overnight` table + `block=overnight` route +
   the card tab (thesis only to start).
3. Premium tracker (baseline + live + classification) + the verdict + toggle 2.
4. Calibration logging + peer/strategy tuning.

### C8. Open risks

- Grounded-search quality/latency for the thesis (why the fetch is at 9:25, not
  9:28 — leaves headroom before the open).
- The verdict heuristic is unvalidated — ship labeled, log it, tune from outcomes.
- RelativeQs's universe is Nasdaq-100; movers outside Simmer's eligible set are
  dropped at import.

### C9. Roster lifecycle: mirror until the open, then freeze

**Before the open the roster is RelativeQs's latest board, on every pull** (07:00, then
about every 5 min until 09:30). RelativeQs returns only its **top 8** movers by gap size,
so names leave and return all morning: a name that left is removed, and a name that comes
back is tagged again on the next pull. A user's own watchlist edits have no say before the
open, because the RQ list is system-wide (Path B).

The RQ roster is **frozen at the open**. The 2%-gap eligibility filter and the
"follow RelativeQs's live board" prune are **pre-market only** (the import window,
~07:00–09:30 ET). Once the market opens the roster is the **last snapshot of
qualified RQ names**, and Simmer's own analysis takes over — the loop no longer
re-imports or prunes against RQ's live `/api/premarket` (which sheds pre-market
movers its dashboard keeps showing "since open"). Completion is tracked by
`imported_date`: set when every mover has a row **placed** (captured *or* pending),
and a restart-safe freeze probe re-sets it after a mid-session restart so a
post-open boot can't re-open the import. Every name's live baseline is taken in the
opening window only (09:33–10:30 ET, §C3b); past that a name without one sits out rather
than taking a misleading mid-session baseline.

**Recovery — `POST /simmer/overnight/resync`** (admin only — `X-Admin-Token:
$ADMIN_API_TOKEN`, *not* the read-only `SIMMER_API_TOKEN`, since this WRITES):
rebuilds today's RQ watchlist rows from the **preserved `simmer_overnight`
snapshot** (analysis rows survive a prune as history). For import users the
`source='rq'` row is re-created; for analyze users the overlay is re-attached only
onto a name they still hold. It re-fetches **nothing** from RelativeQs (respects
the freeze — today's snapshot only). It is a **manual one-shot**: the snapshot
holds every name RQ listed at any point that morning, so it also brings back names that
had left RQ's final pre-open list, and it does so for **every import user**, not just
the operator.

### C10. One owner, one memory

**Two independent paths.** The *regular sweep* evaluates each user's own watchlist
(`sweep.enabled`). The *overnight loop* evaluates today's RQ roster, system-wide, on its
own clock (~1 min for the first 30 min and from 15:45, ~3 min otherwise). Either can run
without the other.

**Overlap.** A watchlist row carrying `overrides.overnight` is on both. For that day the
overnight loop **alone** owns it (`simmer_overnight.owner_check`): the sweep does not
evaluate it, `/simmer/watchlist` returns `rq_owned: true`, `readiness: null` and
`overnight_call`, and the sweep's ready/exit alerts skip that user. Only its tier-1 research (news) is still
refreshed. Ownership is per **row**: a user who opted out of RQ has no overlay and keeps
the regular sweep for the same ticker. When the next weekday's 07:00 import strips the
overlay, the row is back exactly as it was — the import no longer pins an expiry on a
user's own auto-expiry row. A name added mid-day that is already on the roster gets the
overlay at once (`attach_if_on_roster`). Until that 07:00 import the cards keep showing
the last session's final call (`display_session`).

**An empty list explains itself (2026-12-23).** `/simmer/status` carries `rq_board` (`board_view`:
the minimum gap, how many names reached it, the biggest move, in memory), and the watchlist page
says "No overnight mover has reached 2% yet. Biggest: GEHC +1.6%." until one does. The 2%
minimum stays (owner, 2026-12-23).

**Never ownerless.** Owned means tagged *and* readable (`can_serve`). From 09:45 a name with
no captured baseline, or whose read is older than `max_gap_sec` while the market is open,
goes back to the regular sweep — card, alerts and exits — until the overnight engine can
read it again. (With `sweep.enabled` off it is then paused like any other watchlist name.)
Switching the RQ toggles off mid-day releases the user's own rows at once
(`sync_user_overlay`). Alerts do not depend on `overnight_llm.enabled`.

Trade-off: while RQ owns a name it has no readiness envelope, so it is absent from
`/simmer/ready`, the snap card and the poster events, and gets no `simmer_iv_history` row
for that day (unless a non-RQ user also watches it).

**The running decision.** `simmer_overnight.verdict.live` holds the last **confirmed**
call, when it was made, the price it was made at, and any change still being confirmed.
Each check (`simmer_overnight_combiner.advance`) judges the tape against *that*, not
against the 09:30 baseline or the call scored at 10:00:

- the call stops being backed, or the stock moves ≥ `against_min` / `against_frac` × gap
  against the price it was called at → **wait**, after `exit_confirm_sec` (~3 min);
- the other side takes over → **flip**, after `overnight_alert.flip_confirm_sec` (~9 min).
  Either the premium verdict names it, or the stock is twice that distance against the
  call, beyond its opening baseline, and options confirm (`skew_flip`). So a gapped-down
  bull put that keeps diving goes bull put → wait → bear call.
- no fresh read for `max_gap_sec` restarts the clocks — silence never confirms a change.

It is stored, so a restart neither loses nor repeats a change. Thresholds are in the
DB-held `overnight_drift` section and are **provisional**: reasoned, not yet calibrated
on outcomes. The graded forward-test columns (`combiner.final`, `premium_reactive`) are
computed exactly as before and never read `live`.

**Alerts** (`overnight_alert_fanout`) read the same decision the card shows. A sell call
alerts once it reaches `min_conf`. After that **every confirmed change
replaces the old alert, acknowledged or not**: `state="exit"` with `payload.exit` when
the call is off, or a new `overnight` alert (`payload.changed`) when it turned. An
unchanged call never re-pops. The alert has no timer and no daily limit of its own: the
engine alone decides when a call changes. After an exit, a confirmed return to *either* side alerts even below `min_conf` (the number is shown).

**Alert ids and history** (migration 0047; applies to the regular alerts too). Every alert
has its own id. One that takes over from another stores that id in `replaces`, and the old
row gets `replaced_at`: it leaves the feed but is not deleted at that point. `replaces` is unique, so an
alert can be replaced exactly once. If a write half-fails, the next check finds the
replacement by id and only finishes the marking (`_place_alert`). There is no retry loop:
the next check is the retry. A new `ready` fires only once, so a fan-out that hit a failed
read or write stays pending (`_unsent_ready`, in memory) and resumes on the next sweep, for
the users not handled yet, while the pick is still ready. On the first failed read or write
the fan-outs stop instead of trying every remaining user; the feed keeps the alerts already
on screen and shows an error (`supabase: false` from `/simmer/alerts`). A failed alert write emails `SUPPORT_EMAIL` with the error, at
most once an hour (`emailer.notify_admin`). The 07:00 reset deletes
prior-day overnight alerts, replaced ones included.

**Open regular `ready` alerts** on an owned name are corrected here too, one by one: each
becomes a regular exit with its own expiry and legs, also for `notify_overnight` opt-outs.
The overnight engine must have an actual opinion (it has held a side, or a scored read
exists) that contradicts the pick, and have confirmed it: the opening `wait` counts only
after holding `exit_confirm_sec` (`verdict.live.confirmed`), so one opening read cannot
cancel an older position's alert. An iron condor is only taken back by wait/skip.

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
call, and the **in-app alert** reads the same one. See §C10 "One owner, one
memory" for the decision memory and the alert rules. In short: an unchanged call never
re-pops after you acknowledge it; a **confirmed change always does**, replacing the old
alert. The confirm timers belong to the engine and are stored with the decision; the alert
has no timer or daily limit of its own. Failed reads touch nothing. Per-user opt-out
(`notify_overnight`) is unchanged.

## 5c. Daily lifecycle (import / analysis / reset)

- **07:00 ET — import + RQ crowd.** `_should_import` opens at 07:00, front-loading the board so it's ready before the open.
  The **day's first import first clears yesterday's RQ list** (`reset_rq_end_of_day`,
  analysis preserved) — gated by `_new_day_reset_action(today_rows)`: `[]` → reset, rows
  present (restart) → skip, **`None` (read error) → do nothing** (never wipe a live board).
- **~09:20 — near-open re-import.** RelativeQs grows its board through the morning, so one
  idempotent pass near 09:20 catches names added after 07:00 (run_import skips the rest).
- **09:25 — LLM catalyst starts** (`_should_catalyst` floor; an LLM read before the open
  is pointless). No 10:30 ceiling: a **late start** (backend up mid-session) still imports
  and analyzes directly; the loop winds the catalyst down on run_catalyst's `complete`.
- **09:33 — opening read.** First live batch → the baseline → full analysis (§C3b).
- **Late reads are non-predictive.** The LLM read is stamped `llm.at`; a read after ~09:45
  (late start) has its `llm_only`/`combiner_blended` close grades set to `None` + `late_llm`
  so it never contaminates the bake-off as a pre-open call (the reactive candidate is
  already graded from its own `spot_at`).
- **After the close — items stay.** No EOD reset; RQ items remain on the watchlist (market
  closed → nothing analyzes them). They're cleared by the next trading day's first import.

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
paper trade (grade when opened → the last grade the call had before it closed, kept in
`verdict.live.left` once the engine leaves it). It does **not** block or close
trades on its own; trades happen as they do today. Every confirmed call change is also
written to `simmer_overnight_calls` (a few rows per name per day), kept 90 days.

### 9.2 Market bias (per user, per day) — revised 2026-12-19

Settings → **Market bias today**: a toggle, then **Auto** or **Manual**.

- **Auto** (the default) reads a live source, picked by the
  user: **RQ breadth** (default — RelativeQs's share of Nasdaq-100 names up vs yesterday's
  close; ≥60% bullish, ≤40% bearish, else neutral) or **Matrix** — the bias Matrix shows on
  SPX: in levels mode (production) the level engine's combined bias, otherwise its SPX
  GEX label; same five labels; Matrix code is only read. Nasdaq participation comes from
  RQ, so no NDX read. Auto acts on a **settled** reading:
  a new label counts only once it has held 15 min, until then the last settled one stays
  (the day's first reading counts at once). No fresh reading for 20 min → no bias.
- **Manual** — pick bullish / mild bullish / neutral / mild bearish / bearish. On with
  nothing picked = no bias (it does not fall back to neutral).

Stored per user per trading day (`simmer_market_bias`). **Every day starts on, on Auto (RQ
breadth)** (owner, 2026-12-22): the default row is written at the first paper pass, and a
change lasts for that day. It acts only **from 10:00 ET**, only for that user (their alerts and the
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
  (recorded all day; it acts from 10:00; blank = the setting was off),
  auto / manual, the source, and — on Auto — how many times the settled reading changed
  that day before it opened. Rolls off with the trade at 90 days.
- Code: `app/simmer_market_direction.py` (readings, settle rule, restart rebuild from
  today's rows), `combiner.biased_call` (the rule), `simmer_watcher.resolve_bias`.


### 9.6 Cautious P&L (2026-12-23)
Paper fills RQ trades at the mid. On wide quotes that flatters the result (AMAT 292.5/290 put,
Dec 23: mid 0.90, worst price 0.19). Every RQ trade, and any trade the 15:55 backstop closes,
keeps the position's own bid / ask at open and close (`entry_bid/ask`, `exit_bid/ask`, migration
0062, `simmer_paper.quote`); a settled one stores the settlement price twice. The page computes
the cautious P&L (`cautiousPnl` in `paper.ts`): each side fills halfway from the mid to the worst
price, held between 0 and the width. Null when quotes were not saved. News trades already fill at
the ask / bid. Display only: `pnl`, the balance, signals and live orders are unchanged. Not
carried into the 90-day roll-off.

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
- **Closed by the user (owner, 2026-12-23):** a position the user closed on their own is booked
  at their real fill. The broker's order list is searched for filled orders that closed its
  exact contracts after our entry: both legs in one order, or each on its own
  (`close_price`; Tradier's orders of the day, SnapTrade's last 24 h). Looked for at 15:55 for a
  position they took over, and before **every** exit Simmer sends: each leg is followed from our
  entry on (more bought or sold by the user adds to it), and once nothing is left the position
  is closed and no exit goes out, even if the price or the positions can't be read. Priced at
  the first fills covering our quantity; trades after it was closed don't count. An empty positions list alone proves nothing (it can lag) unless they took the position
  over. A price not listed yet is looked up again each minute until 16:05, after the exits; if it
  never shows, P&L stays empty and the row says so.
- **No late same-day entries (owner, 2026-12-22):** in the last 30 min of the session (from
  15:30; 12:30 on a half day) nothing that expires that day is opened: no paper trade in either
  view, no debit twin, no live copy, and a live entry still unfilled then is cancelled. It is
  not moved to the next expiry. Open positions run on to their exit or 15:55; a flip closes the
  old side and opens nothing. The call and its alert are unchanged. Later expiries are not
  affected. (`simmer_paper.too_late_to_open`, `NO_NEW_SAME_DAY_MIN`)
- **Exit:** when the paper trade closes (exit, flip, 3:55 close) — or from 3:55 regardless
  — one 2-leg LIMIT at the spread's **live mid** (Tradier, §C3b). Unfilled after 60 s and the
  mid moved → cancel, and once the broker confirms, re-send at the new mid. No live quote →
  wait a tick. MARKET only from 3 min before the session close (15:57; 12:57 on a half
  day), for what the 3:55 limit didn't fill. Only one order per position is ever working.
- **Manual control (owner, 2026-12-22):** a Simmer order whose price was changed, or that was
  cancelled, by anyone but Simmer (`cancel_at` marks our own cancels) means the user is
  handling it. `manual_at` is set and Simmer sends, re-prices and cancels nothing more for
  that position. A fill of the edited order is still booked. 5 min before the session close,
  if the account still holds the spread, Simmer takes it back and closes it; if not, the row
  is closed with no P&L (the user's own fill isn't read). Price edits are detected on
  Tradier (the order id stays); at SnapTrade brokers an edit replaces the order, so it shows as a cancel.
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
The spread is priced from Tradier — the account's own Tradier connection (as Matrix does),
or the backend's Tradier feed for a SnapTrade account — never from Simmer's sweep data,
which is only the fallback (fixed 2026-12-21: a Yahoo blip failed a
working Tradier account).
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

### 10.6 One account (2026-12-21)

One paper account per user takes every trade, whatever started it; one live setup per
user copies them. Migration `0056_simmer_one_account.sql`.

- **Origin** (`simmer_paper_trades.origin`): `rq` (Path B overnight movers, every row
  before 2026-12-21), `watchlist` (Path A2, the redesigned watchlist path; owner, 2026-12-21). The
  one-open-position index is per origin: (user, symbol, kind, variant, origin). The
  balance and Performance take every origin; rows show an origin tag when not RQ.
- **Structures:** the four verticals plus single long options `buy_call` / `buy_put`
  (`long_strike` only, `short_strike` null; marked at the option's mid, settled at
  intrinsic with no cap). Exit reasons add `stop`, `target`, `expired`.
- **Entry point** for the other paths (`app/simmer_paper.py`):
  `open_trade(user_id, symbol, *, origin, structure, expiration, entry_price,
  short_strike=None, long_strike=None, spot=None, confidence=None, session_date=None,
  variant="base") -> row | None` — None when paper is off for the user, the same position
  is already open for that origin, or the write failed; `PaperRefused` for bad input.
  `close_trade(trade_id, exit_price, *, reason="exit", spot=None) -> bool` — P&L by kind;
  RQ trades stay closed by Path B's own pass (`run()` manages `origin=rq` only).
- **What live copies:** RQ → the credit spread only, in the view the settings choose
  (the debit twin stays paper — owner's call, 2026-12-21). Other origins → credit or
  debit, as booked. **"RQ tickers only"** (`simmer_live_accounts.rq_only`, Broker setup
  checkbox, default **on**): on → RQ only; off → every origin. Still one live position
  per name across origins.
- **Debit orders:** entry LIMIT at paper debit **+1¢**; exit sells at the live mid (never
  under 1¢), same rules as credit. P&L =
  (exit − entry) × 100. Single options go as one-leg orders: Tradier `class=option`,
  SnapTrade `place_force_order` (the call Reflex uses); SnapTrade has no single-option
  preview, so the connection test stays the SPY spread.

## 11. The shared market-data watcher (2026-12-23, owner's rule)
**All of Simmer reads Tradier market data through one watcher, `app/simmer_quotes.py`. It is part
of the Simmer backend, not of Path A or Path B:** `main.py` starts it before both, it imports
neither, and it works while either one is on. Before this, the news listeners fetched their own
quotes, bars and chains, RQ tickers included.

- **One unique list:** every active `simmer_watchlist` symbol plus today's `simmer_overnight`
  names, re-read every 60 s (a failed read keeps the last list). A ticker not on it is still
  served on demand, not refreshed in the background.
- **One fetch for everyone.** It answers the same calls as `TradierClient` (quotes, expirations,
  chains, 1-minute bars, calendar), so a reader is handed the watcher in place of the client. A
  stock-quote miss reads the whole list in one call. Bars (60 s, from 04:00 ET) and chains
  (180 s, from 09:33), both until the day's real close, are kept fresh in the background while someone who accepts data that old
  (`max_age` of 48 s / 144 s or more) read them in the last 15 minutes.
- **The reader says how old and how urgent:** `with quotes.reading(max_age=30, priority="confirm")`.
  Default ages: quote 5 s, chain 10 s, bars 30 s. `max_age=0` fetches now. The setting is per task.
- **Nothing old is served quietly:** a read that can't be made fresh enough raises.
- **One budget:** 60 calls a minute (`cadence.tradier_calls_per_min`). `trade` (paper, live
  entries and exits, and the overnight analysis that decides them) never waits, not even for
  another reader's slow fetch of the same data; `confirm` (breaking news, the overnight engine) goes at once or
  is held at once; `normal` waits its turn, a back-off included, up to 90 s; `background` gives way first. Held calls raise `ReadHeld`
  (`skipped = True`).
- **One back-off:** a 429, or Tradier's 400 "Quota Violation", holds everything but trades for
  30-60 s, readers already queueing included. "Held" is never taken for data: the market guard
  keeps today's last reading, the day's volatility row, outcomes and 10:00/16:00 readings are
  retried, and the overnight pass stops at the first limit error. Tradier's `X-Ratelimit-Used` header is not used: it did not add up across calls.
- **Health** on `/simmer/status` (`quotes`) and `/healthz`: calls by kind and priority, limit hits,
  and `ok = false` after 2 minutes without a good read; the page then shows "Market Data Down".
- **Market hours: one source, `simmer_hours`** (owner, 2026-12-25). Everything Path B and the
  watcher do by the clock follows Tradier's market calendar, read through the reader Matrix uses
  (`poller.matrix_session`): the import (07:00), the 09:25 read, the baseline, calls, the closing
  reading, paper, live, the sweep and the background refresh. Holidays do nothing; a half day ends
  at its real close. The days around today are read ahead (and each once more on the day), so a failed read rarely matters; if
  today itself is unknown it counts as a normal weekday, retried every 10 minutes, and nothing
  trades by mistake because only quotes stamped since that day's open are used.
- **Closed market = no background market-data reads**, except the calendar. The hourly closed
  sweep still picks up SEC filings and news and serves every card as it was at the close; it no
  longer prices a ticker added while closed (its first reading comes at the next open). The day's
  volatility row is taken in the last 10 minutes of the session (at most 3 passes wait for a
  ticker with no analysis; a sweep still running at the close stops there), dated in ET, never on a closed
  day. The closing reading (label "16:00") is taken in the last 5 minutes. A paper close that
  fails is retried each minute until the close, then at the first live quote of the next session.
- **Separate as before:** findings, calls, decisions and tables. Orders never go through it.
- **Outside it:** Matrix, Torque and Reflex share the same Tradier key and its 120 calls a minute.
