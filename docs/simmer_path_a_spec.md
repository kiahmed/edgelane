# Simmer — Path A spec, and the shared Simmer platform

**One of two Simmer specs.** This one holds **Path A** (the per-ticker research engine:
v2 plan + the built v1 readiness engine) **and the Simmer platform both paths run on**
(auth, data model, API, frontend, deploy, config, events). **Path B** — the overnight
RelativeQs movers engine, paper and live trading — is in **`docs/simmer_path_b_spec.md`**.
How to run and operate Simmer: **`docs/simmer_operating_manual.html`**.

| Part | What | Status |
|---|---|---|
| I | Path A v2 — research-first move engine | DRAFT, not built |
| II | The Simmer platform (shared by both paths) | built |
| III | Path A v1 — the premium-selling readiness engine | built; regular sweep paused since 2026-10-28 |
| Appendix A | The original Simmer brief (2026-08), verbatim | history |

Merged 2026-12-20 from: `simmer.md`, `simmer_path_a_v2_spec.md`, `simmer_dte_tiers.md`,
`simmer_earnings.md`, `simmer_events_update.md`, `simmer_off_hours_catalyst.md`,
`simmer_requirments.txt` (all removed; their history is in git).

> *Let it simmer. We'll tell you when it's ready.*

---

> ### 🏷 Branding — Simmer is a **Facades** product
>
> **Public name.** Simmer ships under the **Facades** brand at
> **`simmer.facades.trade`**. **facades.trade replaces EdgeLane** as the public
> name, across the product, the domain, and everything customer-facing. Its
> siblings are **Matrix** (`matrix.facades.trade`) and **Torque** (admin-only,
> no public subdomain yet). The landing page and DNS live in the separate
> **facades-portal** repo.
>
> **Internal name — not public.** The backend deliberately still calls the
> system *edgelane* throughout, and this document follows that convention below:
> the repo, config keys (`edgelane_market.config`, `EDGELANE_API_BASE`), DuckDB
> tables, service names, the `edgelane-simmer` Vercel project, and the
> `window.__EDGELANE_*__` runtime globals all keep the legacy name. **Do not
> rename them.** Read every "EdgeLane" below as the internal system identifier,
> never as a user-facing string — nothing public carries the old name.

---

Simmer is the third Facades product surface, alongside the **market dashboard**
(Matrix) and **Torque**. You give it a watchlist. It watches those names
continuously, and tells you **when a name is ready to have premium sold against
it** — and at which strikes, for one expiration you choose.

It is not a spread *optimizer* (that's Matrix) and it is not an order *builder*
(that's Torque). Simmer answers one question, repeatedly, per ticker:

> **Is this name cooked yet — and if so, what do I sell?**

The output is a ranked, gated recommendation for a **credit spread** (bull put,
bear call, or iron condor) whose short strike sits outside both the expected
move and the structural dealer wall, sold when volatility is rich enough to pay
for the risk.

---

# Part I — Path A v2: research-first move engine

Status: **DRAFT for owner review — nothing built.** Written 2026-12-20.
One section on purpose (owner's call): the functional "what" and the technical "how"
sit side by side, and §15 traces every owner requirement to a section and a test.
§ numbers in Part I refer to Part I.

---

## 0. In one paragraph

You add a ticker. From **04:00 ET** on every trading day, Path A does the research a
trader would never have time for: it reads the last 24 h of news **as one story**, maps
**who and what moves this stock** (CEO, key people and their X handles, regulators,
policy themes, suppliers, peers, scheduled events), checks each of them for anything new,
and watches the pre-market tape to see whether the market agrees. Every 5 minutes in the
session it re-checks, in parallel for all tickers, and says plainly: **what's up, which
way, how big, how sure, and why — with dated sources.** When conviction and the tape line
up it proposes a **debit play** (the big-win lane: get in early on the impulse, take the
premium spike, hold a runner only if the move keeps going); on the side it says whether the name is a good **credit sell**. Every call is
paper-traded and graded, so you can see whether to trust it. Path B is not touched.

**The narrow core (owner, 2026-12-20):** a watchlist name moves 3–5 %+ on news — often
pre-market, before most traders know why. Path A must **notice it within seconds, know why,
confirm it with the tape, and be in a long-premium position early**, then **take profit
into the impulse** — the exponential premium spike of the first minutes is the trade. A
move that gives back after 20–30 minutes doesn't matter: by then the target has filled. If
the move turns into an all-day grind, that's a bonus: a runner rides it. The engine
**projects the move's character** (impulse vs trend day) and, once options trade, the
premium tape must confirm it. Everything else (the morning brief, the movers map,
credit ideas) supports that loop or comes later. §5A is the core loop; §5 the research
around it.

---

## 1. Why v2 — what v1 actually did (measured 2026-12-20)

| Finding | Evidence |
|---|---|
| v1 was built as a **cautious premium-selling engine**, the opposite of "catch the move" | Part III: catalysts *veto* a trade; sentiment "never promotes"; 5 % weight |
| It almost never spoke | 22,554 evaluations (Aug 17 – Dec 16), **98.5 % vetoed**; 346 scored; **28 ≥ 70** |
| Two volatility gates did most of the blocking | `vrp_floor` (IV/RV < 1.15) on 69 % of vetoes, `iv_change_floor` (IV falling) on 64 % |
| Its few calls were unstable | 5 "ready" alerts ever; TSLA flipped bear call ↔ bull put on consecutive days |
| Research was thin | each Finnhub/Alpaca headline scored **alone** by Gemini Flash; no web search, no social/X, no key people, no narrative |
| No pre-market, no premium tape | sweep ran in market hours only; one chain snapshot per sweep (Path B tracks the tape) |
| Serial, coupled | one ticker after another; the sweep also loaded research for Path B's RQ names; it lives in the same file as Path B's loop |
| Earnings "mode" is news-only | price targets / estimates were planned, never built |

v1's sweep has been off since 2026-10-28 (`simmer_engine_settings.sweep.enabled=false`).

---

## 2. Goals and non-goals

**Goals**
- **G1 — Zero research effort.** Add a ticker → the engine does all the homework and says
  what could move it today, which way, how much, how sure, with sources. A busy user can
  follow it blindly if they choose.
- **G2 — Be early to violent moves.** Sniff the move before or as the news breaks
  (people, policy, sector, scheduled events, breaking headlines) and position with a
  **long-premium** play that compounds if right. The first-minutes impulse is the target:
  take profit into the premium spike; a longer grind is a bonus, ridden by a runner.
- **G3 — Still serve the original job.** On the side, say if the name is a good credit sell
  and what spread (the v1 engine's strike math, kept).
- **G4 — Earn trust with evidence.** Every call graded against what the stock did
  (15/30/60 min, close); confidence calibrated; a visible track record.

**Non-goals (now)**
- **No paid news feeds** (Benzinga etc.) — the owner prefers mastering LLM web search with
  a golden dataset. Revisit only if the golden set proves web search can't do it.
- **No edits to Path B** (§3, C1).
- **No real-money orders at launch.** Paper first; live is a later phase (§13).
- No pre-market *execution* in Simmer yet (no broker adapter for it — §8.4).

---

## 3. Hard constraints

- **C1 — Path B untouched.** Not one line of Path B code changes. Path A may *import*
  Path B code read-only only where it is pure and stateless; anything else is **copied**
  into Path A. Allow-list (confirmed by the Path B session, 2026-12-20):
  `simmer_premium_tracker.pick_otm_side / premium_map / volume_map / mean_ratio /
  classify_premium` (pure, no module state; the gap-specific `classify_underlying /
  gap_retraced / build_verdict / analyze` are **not** used) and `simmer_llm.make_llm`.
  The `simmer_llm` adapters' prompts and schema are gap- and credit-specific, so Path A
  **copies** their request/retry/token-reading pattern with its own prompts and schema. Path B-owned code includes
  everything under `simmer_overnight*`, `simmer_premium_tracker`, `simmer_llm/`,
  `simmer_relativeqs`, `simmer_market_direction`, `simmer_paper`, `simmer_live`, and the
  `overnight_loop` / RQ parts of `simmer_watcher.py`. **Path A v2 never edits
  `simmer_watcher.py`** (both paths live in it).
- **C2 — Fully separate runtime.** Own package `app/path_a/`, own asyncio task, own state,
  own tables (`pa_*`), own settings section (`simmer_engine_settings.path_a`), own kill
  switch, own paper account. The only shared-file edits: one line in `main.py` lifespan to
  start the task, router registration, and new migrations. **Market data is the one thing
  that is not separate** (owner, 2026-12-23): it comes from the Simmer backend's shared
  quote watcher (`app/simmer_quotes.py`), which belongs to neither path and keeps working
  when either path is switched off. Findings, decisions, tables and paper accounts stay
  separate.
- **C3 — A ticker may be on both paths.** Each path does its own job on it; neither reads
  the other's decisions (Path A may read Path B's *market-wide* reading, RQ breadth, from
  `market_directions`, read-only — it's a market fact, not a Path B call).
- **C4 — Shared providers; one market-data budget, separate LLM budgets.** Tradier, Gemini
  and OpenAI keys are shared (Tradier's one production token also serves Matrix and live
  orders). **Tradier market data** has one budget for all of Simmer, owned by the shared
  quote watcher (owner, 2026-12-23): one unique ticker list (every active watchlist plus
  today's RQ names), one fetch per ticker and kind, one back-off. Path A no longer keeps
  its own bucket when the watcher runs (see "Tradier budget"). **LLM** calls keep Path A's
  own concurrency limit, back-off and daily cost cap so it can never starve Path B (§11).
  **Path A makes no OpenAI calls 09:20–09:45 ET** — Path B's only catalyst read of the day
  (~8 × 28K-token web searches at 09:25) must not hit a tokens-per-minute 429 — unless Path A
  gets its own OpenAI key. Path A also stays light on Tradier 07:00–09:30, Path B's busiest
  window.
- **C7 — Path B's tables and rows are off-limits for writes.** Never write
  `simmer_overnight*`, `simmer_paper_*` (Path B's balance sums every row, and **Simmer live
  mirrors `source='live'` credit rows to real broker accounts**), or keep Path A state in
  `simmer_watchlist` (the 07:00 reset deletes RQ rows and strips overlays). Path A alerts use
  their own kind/keys in `simmer_alerts` so they never replace a Path B alert chain.
- **C5 — LLM judges, code computes** (CLAUDE.md). Strikes, sizes, scores, thresholds,
  dates and P&L are deterministic code. The LLM reads, summarises, classifies, and states a
  view with sources.
- **C6 — Dated or it doesn't count.** A source only raises conviction if its publish time
  is verified inside the window (§7.3).

---

## 4. Daily timeline (ET, trading days from Tradier's market calendar)

| Time | What runs |
|---|---|
| Ticker added (any time, incl. weekends) | Build its **movers map** right away (§6); queue the next brief |
| **04:00** | **Morning brief** for every Path A ticker (§5, stages S1–S5), in parallel |
| 04:00 – 09:30, every 10 min | **Pre-market watch:** 1-min bars (Tradier serves from 04:00 — verified on SPY/TSLA, 2026-12-18), sector ETF + QQQ/SPY moves; **"what's new since last check"** research every 30 min; webhook events immediately |
| 07:30 – 09:30 | Pre-market options window for the 28 names in `app_config.torque_extended_hours_tickers` — ideas for those are flagged *pre-market eligible* (§8.4) |
| **09:30 – 16:00, every 5 min** (setting: 5–10) | **The cycle** (§5): fan-out per ticker, all tickers in parallel; decision + ideas + paper |
| Any time a webhook event names a ticker | Immediate out-of-cycle evaluation for that ticker (debounced 60 s) |
| 15:55 | Paper positions closed |
| 16:00 – 16:30 | Grade the day's calls (§10) |
| Nights, weekends, holidays | Nothing runs (webhook events are stored only). Half days end at the early close. |

Times come from Tradier's market calendar once per day (holiday → off, half day →
early close), the way Simmer already reads `session_close`.

---

## 5A. The core loop — the move catcher (built first)

**Baseline assumption (owner, 2026-12-20):** our news arrival — web search + Reflex's
interceptor + any listener on the webhook (and a paid wire later, if ever) — is *as early
as we can get*. Everything **after** the news arrives is copied from how event-driven
desks and momentum shops work (§5C). What we can't copy is their microsecond latency
(co-located servers, direct exchange feeds): the first seconds belong to them. Our
window is seconds to minutes — still well ahead of most traders, who learn the "why"
minutes to hours later.

Research backing: news-driven moves tend to **continue** while moves with no news tend to
**reverse** (Jiang, Li & Wang); the market takes about **30 minutes to digest** news (Gao,
Han, Li & Zhou); unexplained overnight gaps partly give back (strongest in small,
illiquid names). Path A trades the **impulse** inside that window, not the day.

1. **Detect** (every few seconds, from the live tape — §5B): a watched name breaks out —
   price move ≥ X× its normal for the time of day *and* volume ≥ Y× its pre-move baseline
   (pre-market: ≥ 3–5 % with a share-count floor, Reflex's tested rule shape). Or a webhook
   / news hit arrives first.
2. **Explain** (one fast grounded call, ≤ ~20 s): "<TICKER> moved +4.1 % in 6 minutes at
   07:42 ET. What happened in the last 60 minutes? Dated sources only." → catalyst type,
   novelty, credibility, direction.
3. **Decide** (code, playbook per event type — §5C): news-backed, fresh, credible, same
   direction as the tape → `go`. A short life is fine — the impulse is the target.
   Move with **no** findable news → no chase (default: skip; a fade idea is shown only if
   the golden set later proves no-news fades pay).
4. **Project the character:** `impulse` (sharp burst, likely partial give-back within
   minutes to ~30 min), `trend day` (sustained grind up/down), or `unclear`, with the
   expected size and horizon, from the event type's history (§5C) and the tape so far.
5. **Act:** long-premium play in the move's direction (§8.3); pre-market-eligible names
   flagged for manual entry (§8.4); paper fill at the first tradable quote.
6. **Validate on premium:** once options trade, the engine tracks the premium of its own
   strikes (Path B's premium logic, copied): the play's premium must expand with the move,
   and IV must not be collapsing under it. No validation within the first minutes → cut.
7. **Take profit into the spike, keep a runner:** most of the position is sold into the
   impulse on a take-profit ladder; a small runner stays only while the projection says
   `trend day` and the tape still agrees, on a trailing stop. Stops and time limits are
   protection, not targets (§8.3).

Latency budget: tape detection < 5 s; explanation ≤ 20 s; idea out < 30 s after the
break. Impulses peak fast, so every stage is measured and graded on lead time.

## 5B. The tape engine — stock order flow, computed in-house

Path B tracks option premium and volume on its own strikes only; it reads no stock order
flow. Path A must, and can, without a vendor:
- **Live trades** for watched names over Tradier's streaming WebSocket (Reflex found REST
  time-and-sales arrives seconds late — its stream design and pre-news-baseline logic are
  **copied**, not shared, since it lives in another repo).
- **Baseline before, compare after:** per-name volume pace for the same time of day
  (20-day), plus a rolling pre-move window; a move is measured against both.
- **Who is aggressive:** trades signed buy/sell by the quote rule (at/above ask = buy,
  at/below bid = sell, tick rule between) → **buy/sell imbalance**, cumulative delta,
  large-print share, VWAP distance, relative volume. This is the stock-side version of
  what order-flow tools sell.
- **Options flow — what we can and can't do:** research shows stock prices lead options
  most of the time (options lead only ~¼ of the time, a bit more on news days, and before
  big earnings surprises). So for *reacting* to news the stock tape comes first. Options
  flow is useful for (a) spotting informed positioning *before* news and (b) confirmation.
  From Tradier chains we can compute **unusual options activity** for watched names
  (volume vs open interest, premium spent, near-the-ask share from quote snapshots, short-
  dated OTM concentration). True sweep/block detection needs trade-by-trade options data
  (an OPRA feed) — the vendor route (e.g. Unusual Whales API, ~$150/month per a 2026
  third-party guide) is held, like paid news, until our own read proves insufficient.


## 5C. The institutional playbook — what we copy after the news arrives

| Desk practice | What Path A does |
|---|---|
| News comes in as **tagged data**: entity, event type, relevance, novelty, sentiment | Every item (webhook, search, feed) is normalised to `{ticker, event_type, relevance, novelty (first report vs repeat), direction, credibility, published_at}`; repeats of an old story score low novelty and can't trigger |
| **Event taxonomy** with a reaction profile per type | Fixed list: earnings beat/miss, guidance, analyst up/downgrade + target change, M&A (target/acquirer), FDA/regulatory, contract/partnership, product launch/recall, executive change, legal/probe, offering/dilution, buyback, index add/drop, macro/policy, key-person post. Each type stores its own history: typical move size, how often it continues, how long the impulse lasts, typical give-back |
| **Event study / historical analogs** | Before acting, look up how this ticker (and its peers) reacted to the same event type before — size, direction, duration. That's the base rate the projection (step 4) starts from |
| **Pre-set playbooks**, not discretion | Per event type: trigger rules, play type, size, take-profit ladder, stop, max hold. No case-by-case judgment at trigger time |
| **Confirmation by abnormal flow** | Price move vs normal for the time of day, volume vs baseline, buy/sell imbalance, VWAP holds (§5B); for options, premium expanding on our strikes |
| **Relative value / sympathy** | The news name's peers and suppliers (from the movers map) get checked for a sympathy move; the sector ETF tells whether it's the stock or the sector |
| **Pre-trade risk checks** | Liquidity (spread width, size at the bid/ask), max loss per trade, max open trades, max per ticker per day, a daily loss limit, no new trades into a scheduled binary event |
| **Execution algorithms** | Limit orders priced off the mid and walked toward the ask within a cap; never chase past a max slippage; skip when spreads blow out (common in the first seconds of an impulse) |
| **Kill switch** | Global and per-ticker switch; auto-off after N consecutive losses or a data/feed fault |
| **Post-trade analysis (TCA)** | Every trade logs: news time, detection time, decision time, fill time, slippage vs mid, premium path, max gain available, captured gain — the feedback that tunes the playbooks |

---

## 5. The per-ticker pipeline (one run = one "cycle")

All stages for a ticker start **concurrently**; all tickers run **concurrently** under a
global limit (default 6 tickers at once, 3 LLM calls at once). A stage that fails or times
out is marked *missing*; the decision runs on what arrived and says what was missing.

| Stage | Kind | What it produces |
|---|---|---|
| **S1 Facts** | code | price, pre-market % and volume vs normal, gap, ATR, expected move (options, market hours), IV/IVP, earnings date + time, macro events today, sector ETF and QQQ/SPY move, RQ breadth (read-only) |
| **S2 News digest** | 1 LLM call | all last-24 h headlines (Finnhub → Alpaca → RSS, v1's fetchers kept) sent **together**: one summarised sentiment, the narrative, the 3–5 items that matter, what's already priced in |
| **S3 Web brief** | 1 grounded LLM call | "As of <time> ET: what happened to <TICKER> in the last 24 h; what's scheduled today; analyst actions; on earnings days price targets, estimates, implied move" — dated sources only |
| **S4 Movers probe** | 1–3 grounded calls | for each movers-map entry: "since <last check>, did <person/regulator/theme> say or do anything relevant to <TICKER>? Quote it, date it, link it" (§6, §7) |
| **S5 Breaking intake** | code | webhook events matched to the ticker since the last cycle (§9) |
| **S6 Tape check** | code | does the price/volume move confirm the story? (direction, size vs ATR, volume vs normal, relative to sector ETF) |
| **S7 Decision** | code (+ LLM view) | direction, conviction 0–100, expected size, horizon, play (§8) |

In the session, S2–S4 don't all re-run every 5 minutes — they run on their own cadence
(S2 every 15 min, S3 every 30 min, S4 every 15 min, "last 60 minutes" delta check every
15 min; settings), and immediately on a webhook hit. S1, S5, S6, S7 run every cycle.

---

## 6. The movers map (who and what moves this stock)

**Honest take on a visual graph:** for an engine meant to auto-execute, a picture is
mostly aesthetic — nobody will study it when a move hits. Its real value is as **data the
machine uses**: (1) the list of whom/what to probe (§5 S4); (2) **matching** — a headline
about Uber's robotaxi plans or China EV rules reaches TSLA through its edges even when it
never says "Tesla"; (3) the "why" trail that lets you trust or audit a call. So the map is
built as nodes + weighted, signed edges (who affects whom, how strongly, which way today);
the UI shows a simple ranked **"today's drivers"** list. A drawn graph is a P5 nice-to-have.

**Catalyst knowledge graph (sibling repo, read 2026-12-20):** robotics sector only, built in
daily batches from Arboryx research findings (15 typed relations — supplies, partners_with,
invests_in, regulates…, each with evidence), stored in Firestore with vector search. Not
real-time and not broad, so it is **not** a breaking-news source. Optional use later:
seed edges for robotics-adjacent names (TSLA, NVDA…) and an "anything on NVDA today?"
lookup as a low-weight extra source. Needs read-only access the owner offered.


**What it is.** A per-ticker list, built by a grounded LLM call when the ticker is added
and refreshed weekly (or on demand), editable by the user:

| Kind | Examples (TSLA) | Stored |
|---|---|---|
| People | Elon Musk (CEO, `@elonmusk`), CFO | name, role, X handle, why they matter |
| Regulators / governments | NHTSA, China MIIT, EU Commission | name, jurisdiction, topics |
| Policy themes | EV tax credits, China EV tariffs, EU CO₂ rules, robotaxi permits | keywords, geographies |
| Companies | BYD, Rivian (peers), Panasonic/CATL (suppliers), Uber (robotaxi rival) | ticker, relation |
| Scheduled | delivery numbers, earnings, investor day, FOMC/CPI | date, expected impact |
| Proxies | sector ETF (XLY/DRIV), QQQ | ticker |

**Rules.** Each entry must cite why (a source). Max ~15 entries per ticker (cost and noise).
Generated generically — nothing is hard-coded for Tesla; the same prompt builds NVDA's
(Jensen Huang, export controls, TSMC, hyperscaler capex), MSTR's (Saylor, Bitcoin price,
ETF flows), PANW's, KLAC's. The user can add/remove entries; user edits win over refreshes.

---

## 7. Web research that's as good as a paid feed

### 7.1 Backends
Default: **Gemini with Google Search grounding** (key already in use; billed per search
query, ~$14 per 1,000 queries after a monthly free allowance — confirm on the pricing page).
Path B's measurements favour it for volume: in its shadow test Gemini used ~0.8K input
tokens per read vs OpenAI's ~28K (web pages are billed as input), ~21 s vs ~24 s, and
agreed with OpenAI on all 33 names. **OpenAI web search** is the second opinion / fallback
(and never 09:20–09:45, C4). Pluggable:
**Perplexity Search API** is an optional third backend because it has a true
`search_recency_filter: "hour"` — used only if the golden set shows Gemini can't hold a
1-hour window.

### 7.2 X / social posts — the honest answer
- **Shortcut (default): Google-grounded search** — "posts by @elonmusk on x.com in the last
  24 h that could affect TSLA" plus news coverage of them. Google does index public X posts,
  but how fast is unverified (claims range from minutes to hours), and it returns the
  **post, not the replies, quote-posts or pushback**. Good enough to catch a market-moving
  post once it's indexed or reported.
- **Upgrade (off by default): xAI `x_search`** for the map's handles only (filter by up to
  20 handles and a date range; replies and threads included). Billed ~$5 per 1,000 posts
  returned (e.g. 40 posts ≈ $0.20) — capped per day. Switched on per ticker **only if** the
  golden set shows the shortcut misses moves that x_search would have caught.

### 7.3 "Only what's new" — recency that's enforced, not hoped for
1. Every prompt states the exact window ("published after 2026-12-21 08:30 ET") and asks
   for each source's URL, publisher, **publish time**, and a verbatim quote.
2. **Code verifies** each cited URL: fetch the page (polite, 3 s timeout, size-capped), read
   its published time (`article:published_time`, JSON-LD `datePublished`, `<time>`); X post
   time from the post id.
3. **Page time when readable, otherwise the provider feed** (measured in P0, 2026-12-20: most
   news sites answer an honest fetcher with 403, and LLMs sometimes cite a dead or made-up
   URL). First, a readable page time verifies the source or drops it as stale or future. A
   source still unverified counts as verified when it matches a headline whose time the
   *provider* stamped (Alpaca, Finnhub, webhook), by URL or shared words. When nothing cited
   verifies, a provider headline may be **added** as a verified source (`feed_match`) only if
   it names the ticker, points the same way as the explanation and is inside the window — so
   a loose word match can never lift conviction past the C6 cap. 404/410 links and bare
   homepages are dropped; a time after "now" is dropped (look-ahead). The fetcher only
   reaches public addresses (resolved, every IP global, pinned, ports 80/443).
4. Source outside the window → dropped. Time unknown → kept as **unverified**: shown, but it
   can never raise conviction (C6).
5. "Nothing new" is a valid, expected answer — the prompt says so explicitly, and a
   "nothing material" result is not an error.

### 7.4 Prompt mastery — golden dataset first (owner's choice over paid feeds)
- **Golden set:** ~150 real cases, each = ticker + timestamp + what was knowable + what the
  stock did next (15/30/60 min, close). Seeds: Path B's 517 graded overnight analyses,
  Reflex's high-impact headline events, recent earnings days, and hand-picked "big move,
  no headline yet" cases (the Elon-type).
- **Replayable parts** (S2 digest, decision rules) are tested offline against stored
  headlines. **Live web search can't time-travel**, so S3/S4 prompts are tested
  **forward**: 2 weeks in shadow (logged, not acted on) before they can trigger anything.
- **Scorecard per prompt version:** direction hit-rate, calibration (does 80 % mean 80 %?),
  false-alarm rate, lead time vs the move's start, stale-source rate, cost per ticker-day.
  A prompt only ships if it beats the current one on the scorecard.
- Prompts are versioned; every call is logged with its version (`pa_llm_calls`).

### 7.5 Prompt lessons inherited from Path B
- Anchor the date in every prompt ("Today is Monday 2026-12-21 … news dated in the window").
- Don't assume a gap mean-reverts; on a fresh, fundamental or sector-wide catalyst weight
  continuation; reserve "fade" for thin, lone, no-news moves.
- Two calls: grounded prose note (decision-first, short) → strict-schema extract.
- Force a concrete cause (≤12 words, never empty).
- Rescale/clamp confidence in the validator (Gemini returns 0–1 or 0–10 at times).
- Never let the LLM do math — pass numbers as one prose line of context.

---

## 8. The decision and the plays

### 8.1 Decision (deterministic)
Inputs, each normalised to −1…+1 with a confidence: news digest, web brief, movers probe,
breaking events, tape check, **market regime** (RQ breadth, QQQ/SPY, sector ETF — a
first-class input, see below), scheduled-event risk.

**Lesson from Path B (measured):** its per-name LLM direction read is right ~47 % of the
time — a coin flip — because most days the whole board extends or fades together, and
reads after ~09:45 weren't predictive. So Path A (a) weighs the market regime heavily and
calls a name *against* the regime only on a verified, stock-specific catalyst; (b) treats
the LLM as an evidence-finder (what happened, when, how credible), not as the
direction oracle — direction comes from the deterministic combination with the tape;
(c) does not trade a decision rule until the golden set shows it beats both a coin flip
and "just follow the regime".
- **Direction** = sign of the weighted sum; **conviction** 0–100 = agreement × source
  quality × verified freshness × tape confirmation. No verified fresh source → conviction
  capped at 50 ("story only").
- **Size** bucket (small/medium/violent) from catalyst type × relative volume × ATR.
- **Horizon:** minutes (breaking), day (morning brief), multi-day (earnings/policy).
- Weights live in `simmer_engine_settings.path_a` and are tuned on the golden set.

### 8.2 States shown per ticker
`quiet` (nothing material) · `watch` (story forming, 50–69) · `go` (≥ 70 and tape agrees)
· `fading` (move's energy is dying: momentum and volume rolling over) · `avoid` (binary
event too close / data missing). Every `go` also carries its **projection**: character
(`impulse` / `trend day` / `unclear`), direction, expected size (% and $), horizon, and
— once options trade — whether the premium tape **validates** it.

### 8.3 Plays
- **Long premium (primary) — built for the impulse.** On `go`: short-dated, near-the-money
  **single long calls/puts** — the most convexity, so a sharp move gives the exponential
  premium jump we're after. A debit vertical (caps the upside, cheaper) is used instead
  when IV is already very high or the spread is too wide for a single option.
  **Exits (defaults, tuned on graded results):**
  - **Take-profit ladder** into the spike: e.g. sell ½ at +50 %, ¼ at +100 %; the
    remainder is the **runner**.
  - **Runner**: kept only while the projection is `trend day` and the tape agrees; trailing
    stop on its premium (e.g. give back at most 30 % of the peak).
  - **Protection, not targets**: stop at −35 %; cut if premium hasn't validated within the
    first few minutes; momentum-fade exit for whatever is still open; hard max hold set per
    event type (not a fixed 30 min); everything out by 15:55.
  - A move that gives back after the take-profits filled is irrelevant — it's graded on
    captured gain.
- **Credit (side lane).** v1's strike math is reused to show "good credit sell?" — but
  `iv_change_floor` and `vrp_floor` become **score penalties, not vetoes** (they blocked
  64 % / 69 % of everything). Owner decision D3.

### 8.4 Pre-market options
For tickers in `app_config.torque_extended_hours_tickers` (28 names, options 07:30–16:15 at
the owner's broker), a 07:30–09:30 `go` is flagged **pre-market eligible**. Simmer can't
price or place pre-market options (Tradier options trade from 09:30; no adapter for that
broker), so the idea shows the stock trigger and suggested strikes from the prior close,
for manual execution; paper fills at the first 09:30 quote. A broker adapter is §13 P5.

---

## 9. Webhook intake — breaking news from any listener

`POST /simmer/path-a/events` — the door every current and future listener posts to
(Reflex's interceptor first; later social listeners, other feeds).
- **Auth:** HMAC-SHA256 of the body with a per-source secret (`X-PathA-Source`,
  `X-PathA-Signature`, `X-PathA-Timestamp` ± 5 min). Unknown source or bad signature → 401.
- **Body:** `{id, source, published_at, headline, url?, tickers?[], companies?[], summary?,
  sentiment?, raw?}`. Idempotent on `(source, id)`.
- **Matching:** explicit tickers, else company names/aliases from the movers map.
- **Effect:** stored in `pa_events`; a match triggers an immediate evaluation of that ticker
  (debounced 60 s). Off-hours: stored, evaluated at 04:00.
- **Reflex side** (its own session's work, not ours): post headlines that mention a watched
  ticker or company, in parallel and never on its signal path (its live-money rule).
  Reflex today analyses every headline against SPY and stores no per-ticker tags, so a
  push is better than us querying its database.

---

## 10. Grading — the trust loop
Every `go`/`watch` call and every paper trade is graded at +15/+30/+60 min and the close:
direction right?, move size vs predicted, max favourable/adverse excursion, time-to-move.
The UI shows each ticker's and the engine's track record, and confidence calibration. The
weekly golden-set refresh adds the newest graded cases.

---

## 11. Cost and load budget
Rough, per ticker per trading day (to be measured in shadow): ~6–10 grounded calls +
~25 plain LLM calls. At ~10 tickers that's on the order of **a few dollars a day** on
Gemini. For scale, Path B's OpenAI reads average ~28K input + ~1.2K output tokens each and
~24 s (p90 35 s); Path B records tokens, not dollars, and stores no citation dates — Path A
records both.
- `path_a.daily_cost_cap_usd` (default 10) is a **hard** ceiling, nothing overspends it. Headroom
  inside it is reserved for breaking news: low-priority calls (movers probes) are refused at
  ≥ 70 %, normal calls (digest, web brief) at ≥ 90 %, the breaking-news path (the fast
  "why did it move" call) up to 100 % and refused beyond; S1/S5/S6 are code and always run.
  Thresholds are settings. Each call reserves its upper-bound cost before it runs, then settles
  to the real cost (a call that may already have been billed — timeout or error after sending —
  settles at the reserved estimate), so concurrent calls can't overshoot. Hard for OpenAI
  (output tokens and tool calls capped per call); for Gemini, hard up to the *assumed* search and
  thinking caps, which the API can't enforce: an overrun is booked and blocks further calls, but
  can exceed the cap by one call's overrun. The day and the OpenAI 09:20–09:45 blackout run on the wall clock (ET); the
  cap resets at 04:00. **For now the ledger is in memory, so the cap is per process** — it is
  persisted in P1, before Path A runs live.
- Separate concurrency limits from Path B (C4); a 429 from any provider backs Path A off
  first.
- Every LLM/search call logged with tokens, searches, cost, latency (`pa_llm_calls`).

---

## 12. Technical design

### 12.1 Layout
```
market/backend/app/path_a/
  loop.py        schedule (calendar-aware), fan-out, debounce, cost cap
  facts.py       S1 + S6 (Tradier quotes/bars/chains; v1 IV/EM math reused)
  news.py        S2 (v1 fetchers reused; one-call digest)
  research.py    S3/S4 grounded calls, backends (gemini | openai | perplexity), date check
  movers_map.py  §6 build/refresh/edit
  decide.py      §8 deterministic decision + plays
  plays.py       debit/credit strike selection (credit = v1 engine math)
  paper.py       Path A paper account (own tables; logic copied, not shared)
  grade.py       §10
  webhook.py     §9
  prompts.py     versioned prompts
routes/simmer_path_a.py    /simmer/path-a/* (UI + webhook)
```
v1 modules (`simmer_news`, `simmer_catalysts`, `simmer_calendar`, `simmer_engine`) are
Path A's own and may be reused; `simmer_watcher.py` is not edited (C1).

### 12.2 Tables (Supabase, new migration; RLS on, service role only)
`pa_mover_maps` (ticker, entries jsonb, built_at, user_edits) · `pa_runs` (ticker, stage,
started/finished, status, output jsonb) · `pa_signals` (ticker, ts, state, direction,
conviction, size, horizon, reasons, sources) · `pa_events` (webhook/news intake) ·
`pa_paper_accounts`, `pa_paper_trades` · `pa_grades` · `pa_llm_calls` (cost ledger) ·
`pa_webhook_sources` (name, secret encrypted). Rolling retention 90 days (like Path B).

### 12.3 Settings (`simmer_engine_settings.path_a`)
`enabled`, `cycle_min` (5–10), `premarket_start` ("04:00"), stage cadences, concurrency,
`daily_cost_cap_usd`, research backend + model, `x_search_enabled`, thresholds, weights,
exit rules, prompt versions.

### 12.4 UI
A **Path A** view per ticker: today's brief (what's up / which way / how big / how sure /
why), dated sources (verified vs unverified), the movers map (editable), the signal
timeline, the ideas (debit first, credit on the side), the track record. Overnight
(Path B) stays as is.

---

### 12.5 Path switches and a separate Simmer service (owner ask, 2026-12-20)

**Path switches (no Path B logic change).** One clear on/off per path:
- **Path A** — `simmer_engine_settings.path_a.enabled` (v2, new) and the existing
  `sweep.enabled` (v1 regular sweep, off since 2026-10-28).
- **Path B** — the existing `RELATIVEQS_OVERNIGHT_ENABLED` (starts/stops `overnight_loop`),
  plus its own sub-switches (`overnight_llm.enabled`, `SIMMER_LIVE_ORDERS`).
- The operating manual lists the switches in one table; no rename of existing keys.

**Routes.** Path A v2 lives only under `/simmer/path-a/*` (§12.1). Existing routes stay
where they are; the route table in the operating manual tags each `/simmer/*` route as
*platform*, *Path A* or *Path B* — documentation, not a code move.

**Separate Simmer service — decided (owner, 2026-12-20): built FIRST, before any Path A v2
code.** Same repo, same Supabase, same config file (and, until 2026-12-30, the same image —
see "Two images, not one" below); a new compose service and
container **`facades-simmer-engine`** (named like `facades-levels-engine`) started with a
role switch (`EDGELANE_ROLE=simmer`; the existing `edgelane-backend` runs `core`):
`main.py` starts only that role's loops and mounts only that role's routers; Cloudflare
routes `/simmer/*` to the Simmer container. Matrix, Torque and the Levels Engine keep their
containers. Both run **on the same machine** on the compose network (`edgelane-network`),
so every call between them is **container to container** (e.g. `http://facades-levels-engine:8791`,
the URL Path B's Matrix-bias read already uses) — nothing leaves the host. What it needs
(checked 2026-12-20):
1. **DuckDB is single-writer per file** — the Simmer tables in `db.py` (`simmer_*`) move to
   their own DuckDB file (one-time copy); Matrix's tables stay. Blocking item.
2. **Matrix bias** — Path B reads it from the Levels Engine over HTTP in production
   (`MATRIX_DECISION_SOURCE=levels`), so no in-process coupling; only the in-memory
   fallback (`engine` mode) would not work across containers — documented, not changed.
3. **Tradier budget** — checked: the code has no shared rate limiter today (each caller
   just backs off on a 429), so two processes make exactly the calls one did. A shared
   budget becomes necessary only when Path A v2's fan-out adds load (§11).
4. Shared helpers (`tradier_client`, `config`, `auth`, `supabase_admin`, the market-hours
   helper) stay shared Python modules — imported, not copied.
5. Behaviour-preserving: no Path B logic changes; the full test suite must stay green and
   one full trading day must match before/after. Deployed outside market hours, with the
   Path B session in the loop.

**As built (2026-12-20; not cut over yet):**
- `app/role.py` — `EDGELANE_ROLE` = `all` (default: one process runs everything, exactly as
  before) | `core` | `simmer`; an unknown value stops the boot. It comes from the
  environment because both containers mount the same config file.
- `main.py` — loops and routers are gated by role: `core` = Matrix poller + evaluator,
  Torque setup/guardian/watchers and every non-Simmer route; `simmer` = Simmer setup +
  `simmer_loop` (which owns Path B's `overnight_loop` and `live_loop`) and `/simmer/*`,
  plus the loopback-only `/internal/prune` for its own DuckDB file. `/healthz` on any role.
- `config.db_path_expanded` — role `simmer` uses `market-simmer-<env>.duckdb` on the same
  volume; `all`/`core` keep `market-<env>.duckdb`.
- `deploy/docker-compose.yml` — service `facades-simmer-engine` (profile `simmer`, host
  port 8792). (Until 2026-12-30 the backend's role came from `EDGELANE_BACKEND_ROLE` in
  `deploy/.env`; each image now has one fixed role.)
- **Two images, not one (owner, 2026-12-30).** Until this date both containers ran the
  same image: role `core` started no Simmer loop and served no `/simmer/*` route, but
  every Simmer file was in it, and every Matrix + Torque file was in Simmer's. The owner:
  "I thought that time you got rid of all the Simmer code from their backend … the simmer
  code being left active there ruins the purpose of separation … get rid of the simmer
  files and code and all the configuration and loop and create their own image, and you
  do the same on your side." Now:
  - **One Dockerfile, a required build argument** `BACKEND=core|simmer` (no default: a
    build that does not say which image it wants fails). `edgelane-backend` and
    `facades-levels-engine` are built with `core`; `facades-simmer-engine` with `simmer`,
    under its own image name (`SIMMER_ENGINE_IMAGE`, default
    `facades-simmer-engine:latest`) — never the Matrix + Torque tag, so recreating one
    service can never start it from the other's code. The role is fixed by the image
    (`EDGELANE_ROLE` = `BACKEND`); `EDGELANE_BACKEND_ROLE` in `deploy/.env` is no longer
    read.
  - **Each image holds the files its own start-up can reach, and nothing else.**
    `tools/image_closure.py` reads the imports of `app/` (every `import`, those inside
    functions included; nothing is run) and walks from the image's entry: the shared
    starter `main.py` plus `core_boot.py` or `simmer_boot.py`, stopping at the other
    one. The Dockerfile's first stage copies the tree, runs `--check` (fails the build if
    a module of the other backend is reachable) and `--prune` (deletes everything outside
    the closure); the final stage copies the result, so no layer of an image ever held
    the other backend's code. `ui/` and `level_engine/` are in `core` only; the SnapTrade
    SDK in `simmer` only. Of `tools/`, an image holds only the scripts that are run inside
    it — Simmer's: `simmer_engine_db.py` (the lease check of `make simmer-engine-restart`)
    and `simmer_fire_event.py`; core's: none — and what those import is part of the image
    by the same walk. The research and replay scripts (`path_a_*.py`) run on the host from
    the checkout and ship in no image: they need lab modules and test data no image has.
  - **`main.py` is the shared starter and holds no product code**: config, database,
    Tradier client, CORS, `/healthz`. It imports `core_boot` (Matrix + Torque: its loops,
    routes, the stop guardian, the strike-profile seed) and `simmer_boot` (Simmer: its
    loops, `/simmer/*`, its part of `/healthz`) only where the role runs them. Role `all`
    — local `make run`, the tests — imports both and behaves as before.
  - **What both backends use moved out of Matrix's files, not copied:**
    `app/market_session.py` (the market calendar — still the one source of market hours),
    `app/tradier_contract.py` (the option-contract normaliser), `app/routes/prune.py` (the
    `/internal/prune` handler). `poller.py` imports them back; the dictionaries are the
    same objects. Shared as they were: config, db, the Tradier clients, supabase_admin,
    auth, entitlements, emailer, logsetup, role, ratelimit, broker_resolver, order_builder,
    walls, dealer_exposures, lookup_tables, level_pick, level_view.
  - **The two places Matrix + Torque reached into Simmer are gone:** `/status` no longer
    carries `simmer_lease` (it is on the engine's `/healthz`), and `earnings_engine.py` —
    used only by `/simmer/*` — is Simmer's file. **The one place Simmer read Matrix's
    memory** (the SPX bias, engine mode only) is a hook: `simmer_market_direction.
    engine_bias`, set by the starter with `core_boot.matrix_bias` when both run in one
    process, `None` in a Simmer-only one (which refuses to start in engine mode).
  - **Kept from growing back:** `tests/test_image_split.py` (nothing of the other backend
    reachable; every product module claimed by one side; prune leaves exactly the image's
    files; the Level Engine finds what it imports) and `tests/test_image_start.py` (each
    pruned tree, in a fresh interpreter, imports every file that was kept and serves its
    own routes and none of the other's, and loads each tool that shipped; `main.py`
    names no product module; a tool the Makefile or `deploy.sh` runs inside a container
    must be on that image's list).
  - **Measured:** `core` 59 modules, `simmer` 127, of 160-odd; the core image 467 MB
    against 514 MB. The gain is separation, not size — the Python base and the packages
    are the size.
  - **Not in this step:** the shared `config.py` still carries Simmer's settings and the
    shared `db.py` Simmer's table definitions (they do nothing in role `core`; splitting
    them touches every `get_settings()` caller), and `tools/simmer_engine_db.py` still
    has the one-time cutover commands (`seed`, `copy-back`, `retire`, `check`) that
    nothing calls any more. Both are open items.
- **The split is permanent.** The cutover (`make deploy-simmer-engine`, done 2026-12) and
  the rollback (`make simmer-engine-rollback`, which brought the backend back as role
  `all`) are removed with their scripts (`ops/simmer_engine_cutover.sh`,
  `simmer_engine_rollback.sh`, `simmer_role_guard.sh`, `simmer_lib.sh`): an image that
  holds one backend cannot run both. To go back a version, run the previous image tag of
  the backend concerned. The tunnel rule `edge.facades.trade ^/simmer/ →
  http://facades-simmer-engine:8789` stays (`tools/simmer_tunnel_route.py`).
- **Updates:** `make deploy-be` / `make deploy-be-restart` build and recreate the Matrix +
  Torque backend; `make simmer-engine-restart` builds and recreates the engine from its
  own image. Engine stopped (crash, `deploy-down`, reboot) → `make simmer-engine-start`.
- **Single runner (migration 0054, `app/simmer_runner.py`):** `simmer_loop` (sweep, Path B
  overnight + live orders) runs only in the process holding the Supabase lease
  `simmer` — ONE name for every environment, because DEVMODE shares the Supabase project
  and live trading's rows (TTL 90 s, renewed every 20 s; released on a clean shutdown,
  so a deploy hands over at once). Any other process —
  a stray `docker compose up`, a local `make run` on the production config, a second
  container — stands by. Take-or-renew is one atomic Postgres call (`rpc
  simmer_take_lease`) judged by the database clock, so a host with a wrong clock can't
  steal it. A holder that can't renew stops its loop 50 s after its last good call
  started (every wait is cut to that deadline, so a hung call can't overrun), always
  before the 90 s expiry; its teardown is capped at 15 s. `simmer_runner.may_act()` says
  whether this process still provably holds the lease (for a check right before a
  broker send). Never gives up: it restarts `simmer_loop` on its own after an
  outage, a lost lease or a crash. Fails closed: no Supabase, no Simmer loops. State on
  the engine's `/healthz` (`simmer_lease`: held | standby, `missing_table`).
  **0054 must be applied (`make db-push`) before this code is deployed**:
  `simmer-engine-restart` refuses without it.
  Known, pre-existing: the Torque guardian lease (0025) still compares client clocks.
- **Guards:** the engine refuses to start unless `MATRIX_DECISION_SOURCE=levels` (in
  engine mode Matrix's bias lives only in the Matrix process). Running Simmer twice or
  nowhere by a wrong role is no longer possible: each image has one role.
- Ops tools use the engine's container by name: `make db-prune ENGINE=simmer` and `make
  simmer-fire-event` act on `facades-simmer-engine` and fail when it is not running.
  Also: `make simmer-engine-status | -logs | -restart | -start`.
- Tests: `tests/test_role.py` (role parsing, per-role DuckDB file, routes — `all` serves
  exactly what it did, `core` + `simmer` = `all` — loops per role, the levels-mode guard,
  tunnel rule, DuckDB seed and copy-back).
- Known, pre-existing: `make simmer-fire-event` opens the live DuckDB file from a second
  process (`docker exec`), which DuckDB's single-writer lock can refuse — true before the
  split too; to move behind an internal HTTP route like `/internal/prune`.
- **Cut over 2026-12-20 21:35 ET.** The same evening the backend's stale `simmer_*` rows
  were emptied (`simmer_engine_db.py trim-core`: 9 tables, 100,412 rows; backup
  `market-prod.duckdb.pretrim-202612202140` in the volume). The tables stay, empty, because the
  shared schema recreates them on boot and rollback copies into them.
- Left for later: Simmer's file still holds a frozen pre-cutover copy of the Matrix tables
  (harmless, nothing reads it), and the backend's file doesn't shrink until it's rewritten.

## 13. Phases (each ends with tests + review + the owner's go)
**Step 0 — separate Simmer service** (§12.5), its own review + one-day before/after
check, then Path A v2 phases. Re-ordered for the narrow core (§5A first):
- **P0 Lab** — golden set of past 3–5 %+ news moves on liquid names, tape-engine replay on
  recorded trades, prompt versions + scorecard; then 2 weeks of forward shadow.
- **P1 Move catcher** — tape engine (§5B), detector, fast "why did it move" call, decision,
  debit idea, webhook intake, Path A paper, grading. Research is only the explain step.
- **P2 Morning brief + map** — 04:00 brief, movers map as data, news digest, movers probes,
  "today's drivers" UI, credit side lane.
- **P3 Trust loop** — calibration, track record, weights tuned on graded results.
- **P4 Live** — real orders for Path A (own mirror, same safety rules as Simmer live).
- **P5 Optional** — drawn graph view, catalyst-knowledge-graph lookup, xAI x_search,
  Perplexity backend, unusual-options vendor, pre-market broker adapter, more listeners.

---

## 14. Test plan
- **Unit:** every deterministic rule (decision math, date verification, debounce, cost cap,
  calendar gating, webhook HMAC/idempotency, strike selection, exits).
- **Contract:** fake LLM/search backends returning stale, undated, empty, malformed and
  contradictory answers → the engine degrades as specified.
- **Isolation (C1/C2):** a test that fails if any Path A module writes a Path B table or
  imports Path B code outside the allow-list; review rule: Path A commits touch only
  Path A files + the listed shared lines.
- **Timing:** off-hours/weekend/holiday/half-day runs do nothing; 04:00 brief fires once.
- **Golden set:** scorecard per prompt version (§7.4).
- **Shadow:** 2 weeks live-forward before P2 signals can open paper trades.

---

## 15. Requirement traceability (owner's asks, 2026-12-20)

| # | Requirement | Where | Test |
|---|---|---|---|
| R1 | Find Path A's gaps vs what it was built for | §1 | — |
| R2 | One summarised sentiment from all news, not per item | §5 S2 | unit + golden |
| R3 | Second-level prompt: did key people/regulators/themes do anything in the last 24 h — generic per ticker, not hard-coded | §6, §5 S4 | contract + golden |
| R4 | Very specific, no garbage: tight window, sources dated and verified | §7.3, C6 | unit (date check) |
| R5 | Validate in pre-market; start at 04:00 | §4, §5 S6 | timing |
| R6 | Every day; extra depth on earnings days (price targets, estimates) | §5 S3 | contract |
| R7 | Use existing tools vs build — LLM + Google search first, no Benzinga | §2, §7.1 | — |
| R8 | X posts: shortcut via Google search; know its limits (no replies) | §7.2 | golden (shortcut vs x_search) |
| R9 | "Anything in the last hour?" checks | §5, §7.3 | unit + shadow |
| R10 | Golden dataset + prompt tuning instead of paid feeds | §7.4 | scorecard |
| R11 | Webhook for Reflex's interceptor and future listeners | §9 | unit (HMAC, idempotency) |
| R12 | Catch the impulse in the first minutes; get in early | §5A, §8.3 (TP ladder) | grading |
| R13 | Debit plays primary; credit ideas on the side | §8.3 | unit |
| R14 | Keep the original job: add a ticker → full research, spreads to sell, hidden factors | §0, §6, §8.3 | UI + contract |
| R15 | User can trust and follow blindly → graded track record | §10 | grading |
| R16 | Pre-market options names (owner's broker list) | §8.4 | unit |
| R17 | Diversified brokers possible later | §13 P4–P5 | — |
| R18 | Path B code untouched; consume or copy; fully independent | C1, C2 | isolation |
| R19 | Ticker can be on both paths | C3 | isolation |
| R20 | Fan-out in parallel, cycle 5–10 min, composite score + direction per moment | §5, §8.1 | unit + load |
| R21 | Nothing off-hours/weekends | §4 | timing |
| R22 | One spec (functional + technical) | this doc | — |
| R23 | Track every requirement and test it every way | §14, §15 | — |
| R24 | Map as a visual graph — honest value check | §6 (data first; drawn graph P5) | — |
| R25 | Consider the catalyst knowledge graph | §6 | — |
| R26 | Narrow core: catch 3–5 % news moves (esp. pre-market) before the crowd | §0, §5A | replay + shadow |
| R27 | Learn from how institutional desks do it | §5A | — |
| R28 | Stock-level heavy lifting (Reflex only picks ETFs, no premium tracking) | §5A, §5B, §8 | — |
| R29 | Volume baseline before vs after the move; which way it's going | §5B | unit + replay |
| R30 | Order flow: compute in-house vs vendor; is options flow lagging? | §5B | replay |
| R31 | Short impulses are the main target — TP into the spike; give-back after doesn't matter | §0, §5A (7), §8.3 | replay (captured gain) |
| R32 | Day-long grind = bonus: project it, ride a runner | §5A (4, 7), §8.3 | grading |
| R33 | Projection shown; premium validates it once the market opens | §5A (4, 6), §8.2 | unit + replay |
| R34 | News arrival = our baseline; copy the institutional process after it | §5A, §5C | — |
| R35 | One flag per path to turn it on/off, without touching path logic | §12.5 | unit (loop start/skip) |
| R36 | Clear route ownership (platform / Path A / Path B) | §12.5 | — |
| R37 | Simmer backend runs as its own process, same DB | §12.5 | full suite + 1-day before/after match |

---

## 16. Open items / owner decisions
- **D1** Grounded-search backend default: Gemini (proposed) vs OpenAI.
- **D2** Cycle length: 5 min (proposed) vs 10.
- **D3** Credit lane: turn `iv_change_floor` / `vrp_floor` into penalties (proposed).
- **D4** Default long-premium exits (TP ladder ½ at +50 %, ¼ at +100 %, runner on a 30 %
  trailing stop; stop −35 %; max hold per event type) — to be tuned on graded results.
- **D5** Daily cost cap (proposed $10).
- **D6** Path A paper/live: who can use it (admin only first, proposed).
- **Answered by the Path B session (2026-12-20):** import allow-list (C1), shared limits and
  off-limits tables (C4, C7), real latency/tokens (§7.1, §11), prompt lessons (§7.5).
- **Owner decisions 2026-12-21 (supersede the proposals above where they differ):**
  - One system: one paper account per user takes every trade; origins are only `rq` and
    `watchlist` (Path A2 incl. the readiness sweep). No "Path A/B" in the UI.
  - A Path A signal executes as is — no extra execution-level guard.
  - **D4 replaced:** watchlist trades exit on a per-user **stop loss / take profit** (default
    SL 25 %, TP 40 % of the entry premium), set by the user in the UI and stored per user
    (per-ticker override allowed); anything still open closes at 15:55 the same day, the way
    RQ trades close. No overnight holds.
  - **D6 replaced:** analysis runs once per ticker and is shown to every user who watches the
    ticker (RQ tickers are an overlay on everyone). Not admin-only.
  - Data: Simmer's provider moves from Yahoo to Tradier (pre-market / extended hours); Path
    A2 pulls 1-min bars plus regular option-chain snapshots per ticker, once per ticker.
  - Retention: all Simmer pruning hangs off one scheduled Simmer pruner (07:00 ET).
- **Open (later):** per-user, per-ticker toggle "don't close the same day" (overnight hold)
  for watchlist trades — needs Path B's 15:55 backstop and live exits to honour it.

## 17. Risks
- **Web search lag.** Google may index a post minutes to hours late; the golden set measures
  it, and x_search is the upgrade if it matters.
- **Hallucinated or stale sources.** Code-side date verification (§7.3) and "unverified
  never raises conviction".
- **Over-trading on noise.** `go` needs verified fresh sources *and* tape confirmation; shadow
  period before paper; graded before live.
- **Cost creep.** Daily cap with graceful degradation; per-call ledger.
- **Coupling with Path B.** Separate package, tables, task, budgets; isolation test.
- **We copy the process, not the latency.** Desks are in within milliseconds; we're in
  seconds to minutes. Mitigated by measuring lead time per trade (§5C TCA) and only
  keeping playbooks whose captured gain survives our real delays and spreads.
- **Impulse spreads.** Option spreads blow out in the first seconds; execution caps
  slippage and skips rather than chasing.
- **The LLM can't call direction on its own** (Path B: ~47 %). Mitigated by §8.1 — regime
  first, LLM as evidence, tape confirmation, golden-set proof before any trade. If the
  golden set can't beat "follow the regime", Path A ships as a research brief only.

## 18. Listeners redesign — news first, many ears (owner, 2026-12-21)

Supersedes the move-first trigger of §5A and the X shortcut of §7.2. What carries over:
research cost caps and ledger (§7, §11), tape checks (§5B), decision and plays (§8), paper booking,
exits and grading.

### 18.1 Goal and latency budget
- Catch breaking-news moves of the kind where **3–5 minute candles run for 10–20 minutes**.
  This is a momentum tool for the day, or for the moment the momentum arrives. Nothing is
  carried overnight.
- Latency budget:
  - hear the item within **≤ 2 min** of the original publish time;
  - the LLM verdict within **≤ 30 s** of hearing it;
  - in the trade within **≤ 3 min** of the original publish time.
- We don't aim to beat terminal / HFT feeds (they react in milliseconds). We aim to beat most
  retail traders, and to be early enough in the 10–20 minute run.

### 18.2 Where news appears first, and the listener for each platform
| Kind of news | First appears | Listener | Cost |
|---|---|---|---|
| Company announcements (Reg FD) | PR wires, SEC 8-K, the company's named X / IR channel | EDGAR latest-filings poll; PR Newswire / Business Wire / GlobeNewswire feeds | free |
| Newsroom headlines (upgrades, deals, government action) | Benzinga newsroom | Alpaca news websocket (Benzinga source, existing keys), all symbols | free |
| CEO / executive / insider posts | X | X API filtered stream: one rule per handle, billed per post delivered | ~$30–100/mo |
| Unreported (leak, block buyer) | price / volume | Tradier 1-min bars (tape) | existing |

- Finnhub is an aggregator and too slow to trigger, so it is dropped as a trigger.
- LinkedIn is for long-form discussion, not breaking news, and has no API for reading feeds.
  It is not used.
- StockTwits: API access to be verified in phase 2.

**X delivery (checked 2026-12-21).** Push-to-webhook for filtered stream is Enterprise-only.
On pay-per-use we hold **one** open filtered-stream connection (`GET /2/tweets/search/stream`)
and X pushes each matching post down it within seconds. This is not polling.
- Rules are `from:handle` terms packed per rule (≤ 1,024 chars, ≤ 1,000 rules), with `-is:retweet`.
- A watched account's own posts and replies arrive. Replies *to* it don't (too noisy).
- Rules take effect in about 20 s, without reconnecting.
- Credentials: the existing X app shared with soljet-postiz, through an app-only bearer minted
  from its consumer key/secret. Path A only ever adds or deletes rules tagged `pa:`.
- With zero credit the listener reports `no_credit` and retries every 15 min.

### 18.3 Per-ticker analyst and a dynamic source registry
- **One analyst per ticker**, running concurrently: one asyncio task per watched ticker.
  The ticker set is watchlist ∪ RQ.
- Each analyst has **its own, variable number of sources**, held in the table `pa_sources`.
  Columns:
  - `ticker`, `platform` (x | wire | edgar | benzinga | ir | rss | stocktwits | …), and
    `handle_or_url`;
  - `origin` (auto | manual), `weight`, `enabled`;
  - stats: hits, lead time, false alarms.
- The **source map** auto-fills the registry. It is produced by the LLM (formerly the movers
  map, §6) and refreshed weekly. It lists the company and executive X handles, the wire the
  company uses, the IR page, and sector trade press. Manual rows (phase 2) always win.
- Listeners are **per platform and shared**, not per source. For example, there is one X stream
  whose rules are generated from every enabled X row (limit: 1,000 rules). A router hands each
  item to the analyst(s) whose registry matches it. Adding a source is a data change, not a code
  change.

### 18.4 The day story
- Each analyst keeps one running story per ET day. It starts empty at the 07:00 new-day reset;
  items from 04:00 pre-market onward count toward that day.
- One line per event: time, source, gist, direction, materiality.
- **Novelty check.** Each new item is judged against the story. A repeat (a second outlet, a
  repost) adds weight but never triggers; only new information can start a trade.
- **Momentum window.** A story stays live while share volume and option flow stay above the
  pre-story baseline. Then it is marked spent and cannot trigger again.
- The story is wiped at 07:00. Persisted separately:
  - the source registry (no news);
  - the grading log (heard-at, published-at, move-at, outcome), under the 90-day roll-off,
    never fed back into a later day's story.

### 18.5 The flow per item
1. **Code filter (free).** Dedupe, ticker match, freshness (published ≤ 15 min ago, adjustable).
2. **Free LLM (OpenRouter `:free`).** Inputs: the item plus the day story. Outputs: relevant? new?
   direction, sentiment, materiality. If it is not new, strong and directional, stop here.
3. **Paid LLM, only when step 2 says material.** It assimilates the item, the story and the
   other sources, and gives the final verdict. A grounded search corroborates when the item is
   single-source.
4. **Stock check.** The Tradier 1-min bars show a volume surge against the pre-story baseline,
   with price moving in the verdict's direction.
5. **Options check.** On the matching side, premium and volume rise against the pre-story
   chain snapshot.
6. **Trade.** A debit trade in each watching user's paper account. It exits on that user's
   SL/TP, or at 15:55.

Tape-only path — the volume watch (the tape moves with no item). **Move first, reason
second** (owner, 2026-12-22):
- The stock / options check runs first, in the move's own direction. It is code only, no
  model call. A move that reaches no tier ends `unconfirmed` and is never searched
  (`verdict`: "not searched: the move did not qualify").
- Only a move that reaches a tier (`strong` or `stock_only`) gets the grounded "why?"
  search. It counts only if a reason is found, it points the way the stock moved, and it
  passes the same sentiment / materiality bar as any news. The stock is then re-checked
  once on prices read after the search (`tape.refresh_bars`), against the same test the
  tier was reached on — the big bar for `stock_only` — because the search took time.
- A move already called today (`same_move_min`) is not searched again.
- No reason found → **no trade** (it could be a fund buying): `unconfirmed`, with
  `decision.data.unexplained` so these cases can be counted later.
- After the last time a trade can open today (`booking_stop`, §18.16: 10 minutes before
  the close) a volume or options item is recorded and not analysed.
- Volume *tracking* itself — the baseline, the surge multiple, the move — is unchanged and
  never sent to a model.

**Confirm gate — early fire and tiers (owner, 2026-12-22).** Options are not a hard gate:
volume often leads, and waiting for the chain can be too late.
- The stock is checked right after the verdict, then every `confirm_every_s` (30 s) until
  `confirm_window_s` (300 s) after the item was heard. The first pass wins; the time to
  confirm is recorded.
- Tiers (`decision.data.tier`):
  - `strong` — stock and options both confirm.
  - `stock_only` — a *big* stock confirm (volume ≥ `big_volume_x`, default 2 × the surge
    threshold, or move ≥ `big_move_pct`, default 2 × the move threshold) while options are
    neutral, unavailable or closed. The chain then only picks the entry contract (tightest
    near-the-money spread). Pre-market / after-hours can fire this; the play notes
    "options open 09:30 ET".
  - `flow_lead` — see the options-first path below.
  - Not confirmed: options *contradict* (the opposite side's premium and volume surge), or a
    small stock confirm with neutral options.

Options-first path — the reverse analysis (`listeners/options_flow.py`, toggle
`listeners.options_flow`, on by default):
- 09:30–16:00 ET only. Every `flow_poll_s` (180 s) it reads at most `flow_max_tickers` (20)
  tickers, rotating, one request chain at a time. Snapshots are shared with the baseline
  watcher (a ticker is never read twice within 60 s) and kept as baselines.
- Unusual activity on one side, versus the previous snapshot: volume delta (scaled to one
  interval) ≥ `flow_volume_x` (5) × the median of that side's earlier deltas today (floor
  `flow_min_contracts`, 200; at least two earlier deltas), average mid up ≥
  `flow_premium_pct` (15 %), the stock has not yet moved `move_min_pct`, and the other side
  did not spike too. At most one item per ticker per `flow_cooldown_min` (20).
- The item (platform `options`) first gets the grounded "why?". A reason → the normal gate.
  No reason → the stock is still watched for `confirm_window_s`; a break in the flow's
  direction → would trade, tier `flow_lead`; else not confirmed.

ETFs (`etfs.py`): the market desk maps market-wide news to SPY/QQQ and sectors to their ETFs
(semis → SMH/SOXX, tech → XLK/QQQ, banks → XLF/KRE, energy → XLE, …; at most 3 per post,
after the single names) and starts on-demand ETF analysts when the Tradier symbol check
passes. ETFs are never taken from the watchlist and never routed by name alias. SPX, NDX,
RUT, DJX, VIX and VIX3M are never listened to.

### 18.6 LLM routing — OpenRouter
- **One client** for all calls: OpenRouter's OpenAI-compatible chat endpoint, with one key.
  A credit limit is set on the key in OpenRouter, and our CostLedger cap applies on top.
- **Two tiers, configured in the DB** under `simmer_engine_settings.path_a.llm` (no code change
  to swap models):
  - `free`: an ordered list of `:free` models, sent as OpenRouter's `models` fallback array.
    Used for steps 2 and 5-style small judgements: relevance, novelty, sentiment,
    direction, validation.
  - `paid`: an ordered list of paid models, with `provider.sort = "price"` and `max_price`. Used
    for step 3 (multi-source assimilation, final verdict) and the weekly source map.
- **Free-tier limits.** 20 req/min. Per day: 50 req, or **1,000 req once ≥ $10 of credits have
  been bought** (lifetime). When the free tier is rate-limited:
  - material-priority items escalate to the paid tier;
  - everything else is skipped and logged.
- **Privacy.** Prompts carry only public news text, the day story and market numbers, and never
  any user or account data. Free models may log prompts, which is acceptable for public text.
  `provider.data_collection` is configurable.
- **Grounded web search** stays on Gemini (§7.1), used only on fired events, never as a poller.
  Polling search every minute per ticker would cost about $270/day and still lag the index.
- **Routing after the free-vs-paid comparison (2026-12-22, 83 real prompts).** This
  supersedes the tier use above:
  - **Desk triage and judge:** the free list, in order `z-ai/glm-5.3:free` →
    `nvidia/nemotron-3-ultra-550b-a55b:free` → `openrouter/free`; when every free model is
    busy, **Gemini 3.8 Flash direct**. No OpenRouter paid escalation (paid only if there is
    no Gemini backend at all).
  - **Verdict** (gates a would-trade): **Gemini 3.8 Flash direct** first (best judgement;
    Flash-Lite over-passed 8 of 31, GPT-6 Luna passed 0). OpenRouter paid
    (`gemini-3.5-flash-lite`, then `gpt-6-luna`) only when Gemini fails (error or
    unreadable output) — never on the cost cap or the closed window.
  - Free timeout 12 s → **18 s** (Nemotron missed 29% of calls at 12 s). Intellect-4 and
    Gemma 4 are dropped (every call 429); an older settings row listing them still loads,
    with those two ignored.
  - The LLM pill: Gemini answering the verdict is "up". "fallback" means Gemini answered a
    desk / judge call (free tier missed) or OpenRouter paid answered the verdict.

### 18.7 Visual manageability
- **Live flow page per ticker** (Simmer admin). It shows:
  - the analyst's sources and their health;
  - today's story;
  - every item's path through §18.5, with the reason it stopped or traded.
  No code reading needed.
- **n8n (optional, later)** may host the slow, non-latency jobs: the weekly source-map refresh,
  phase-2 rehearsals, notifications. These call the backend's API.
- The hot path (listeners → analyst → checks → trade) stays in the engine, because a second
  runtime adds latency and failure points.
- **CrewAI is not adopted.** It is code-only, and it is a multi-agent chat layer over what must be
  a deterministic, sub-minute gate.

### 18.8 Stages
- **Stage 1 — listen only, about one week, no trades.** Build §18.2–§18.6 plus the flow page. Per
  item, log heard-at vs published-at vs first price move, and the would-be trade. Pass when:
  - most material items are heard ≤ 2 min after the original; and
  - the volume and options checks pick moves that kept running.

  **If it fails: sunset Path A2**, with the numbers.
- **Stage 2 — paper trades**, on the owner's go after Stage 1 — **go given 2026-12-22**, see §18.16.
- **Phase 2 — manage and rehearse:**
  - **Manual sources per ticker** (UI): add or remove an X account, a StockTwits handle or a
    feed, e.g. for PANW.
  - **Rehearsal briefs** for expected catalysts (a decision, a partnership, a ruling). Before
    the event, the paid LLM builds the consensus expectation and a short scenario tree: "if X,
    then likely Y". The brief is fed as context when the item lands. The market moves on the
    *surprise* against the expectation, so the verdict judges the surprise, not the headline.

### 18.9 Cost (monthly, estimate)
| Item | Cost |
|---|---|
| X API pay-per-use (post reads at $0.005; capped in X billing) | ~$30–100 |
| OpenRouter: free tier plus paid on material items only (≥ $10 one-time credit unlocks 1,000 free/day) | ~$10–25 |
| Gemini grounded search, fired events only (5,000/mo free, then $14 per 1,000) | ~$0–15 |
| Alpaca/Benzinga, EDGAR, wires, Tradier | $0 (existing / free) |

### 18.10 Owner actions
- X: the existing app (shared with soljet-postiz) is already wired: its consumer key/secret are
  copied into config. **Add credits and set a spend cap** in the X developer console.
- Create an OpenRouter key with a credit limit, and buy ≥ $10 of credits.
- **Deploy order:** apply migration 0057 (`make db-push`) **before** deploying this engine
  build. The Path A loop's cost-cap seed now calls `pa_llm_spend_since_excluding`, which
  only 0057 creates. Deploy first and the live loop refuses all research (fail closed, but
  blind) until 0057 is applied.
- Secrets go in `edgelane_market.config` only: `OPENROUTER_API_KEY`, `X_API_KEY`, `X_API_SECRET`
  (optionally `X_BEARER_TOKEN`). Switch Stage 1 on with the `path_a_listen` settings row
  (`{"enabled": true}`).

### 18.11 Market desk — key people, any ticker (owner, 2026-12-21)
Some accounts move stocks whatever the ticker: Musk, the President and White House, the Fed,
Treasury, SEC, FTC, Commerce, USTR, and a few headline accounts. They are `pa_sources` rows with
ticker `*` (X only; 0057 seeds 12, `origin auto`). They ride the same X stream. The router sends
their posts to the **market desk** (`listen/desk.py`), which records each as a flow item under
ticker `*`:

1. **Filter (code).** Drop a post with under 40 characters once @mentions, links and emoji are
   removed, unless it has a $CASHTAG or a business keyword. Drop a reply to a non-global account
   with under 80 characters. Caps: 30 triage calls per author and 120 in total per ET day. A post
   already triaged (in memory, or saved before a restart) is never triaged again.
2. **Triage (free tier).** If there is no OpenRouter key or the free tier is busy, Gemini is used
   under the daily cap; the paid tier never is. The triage answers which US tickers, sectors or
   the whole market the post moves, which way and how much. Code then validates the answer: the
   ticker format, private companies and index ETFs dropped, at most 6 tickers, numbers clamped.
3. **Decision.** A post at or above `min_materiality` routes every ticker named with confidence
   ≥ 0.6:
   - A ticker that has an analyst gets a copy of the post (`symbols=(T,)`, `meta.desk`) and runs
     the normal flow. A ticker the router already reached through its own sources gets no second
     copy.
   - Any other ticker is first checked to exist (one batched Tradier quote). It then gets an
     **on-demand analyst** for the rest of the ET day: at most 5 per post and 20 per day, inside
     the 60-ticker budget. The flow page marks these with ◆.
   - Market-wide or sector news at materiality ≥ 0.7 is **published once** (below).

Settings: `path_a_listen.desk` holds `enabled`, `min_text_chars`, `min_reply_chars`,
`per_author_daily`, `total_daily`, `min_ticker_confidence`, `max_tickers_per_post`,
`max_new_per_post`, `max_on_demand_daily` (≤ 60) and `publish_min_materiality`.

**X spend guards.**
- Before an auto X row becomes a stream rule, the handle is checked with one batched user lookup
  (`/2/users/by`, ≤ 100 names). It passes only if:
  - the account exists and is not protected;
  - `verified_type` is business or government, or else it has ≥ 5,000 followers (a paid blue
    check alone proves nothing);
  - its name and bio don't call it a parody, fan, unofficial or satire account, or "not
    affiliated" (every row, the globals too);
  - for rows claiming to be the company or its people, the name or bio names the company.
    That is every label except reporter / analyst / journalist; a missing or unknown label
    counts as a claim. With no company aliases to match, it fails ("can't confirm company").
- A row that fails is kept but disabled, with the reason in its note. A row that passes gets an
  `[x:ok <date> …]` note. Results are cached for 7 days. Manual rows skip the check.
- **Changed 2026-12-25 (§18.25):** the website on the profile also ties an account to its
  company, a small company's own account can pass below 5,000 followers, an account that
  says it is no longer active fails, and a rejection is judged again.
- `x_max_handles` (200) caps how many handles are followed: manual rows first, then the globals,
  then auto rows.
- `x_daily_post_cap` (2,000 ≈ $10/day) counts each post delivered plus 2 per user looked up. At
  the cap the stream closes (state `cap`) and reopens the next ET day.
- The day's usage is kept in `pa_x_usage` (0057). It is saved every 50 posts, after each
  lookup, and at stop, and read back on start. Until it is read, the stream and the lookups
  stay closed, retried every minute, so a restart can't grant a second 2,000.

**Restart safety.** On start, billed LLM calls wait until today's `listen_%` spend has been read
back from `pa_llm_calls` (RPC `pa_llm_spend_since_stage`, 0057). There is one shared read;
concurrent callers wait up to 15 s for it, and the same happens at ET midnight. Free-tier calls
never wait. Path A1's cap seed now excludes `listen_%` (RPC `pa_llm_spend_since_excluding`,
0057), so each cap counts only its own spend, and both fail closed.

**Publish — `facades.market-movers` (Pub/Sub).**
- Off by default: `MARKET_MOVERS_ENABLED=false`. The topic is `MARKET_MOVERS_TOPIC` and the
  project is `GCP_PROJECT`.
- One message per desk item id: it is deduped in memory, never raises, and the result is recorded
  on the item's decision step.
- Attributes: `product=simmer`, `kind=market-mover`, `event_id`, `version`, `market_wide`.
- Body (JSON, ≤ 16 KB):

| Field | Type | Meaning |
|---|---|---|
| `id` | string | the desk item id (stable: uuid5 of `*`, platform, post key) — dedupe on it |
| `at` | ISO 8601 | when the post was published (else heard) |
| `source` | `"x"` | platform |
| `author` | string | X username, lower case |
| `url` | string\|null | the post |
| `headline` | string ≤ 400 | the post's first line |
| `gist` | string ≤ 200 | the desk's ≤ 20-word reading |
| `market_wide` | bool | moves the whole market |
| `market_direction` | `up`\|`down`\|`none` | for the market |
| `materiality` | number 0–1 | 2 decimals |
| `sectors` | `[{name, direction}]` ≤ 8 | sectors / industries affected |
| `tickers` | `[{ticker, direction, confidence, why}]` ≤ 6 | tickers named |
| `version` | `"1"` | schema version; a new field never changes the meaning of an old one |

Subscribers (Reflex, postiz) are opt-in, and their owners wire them. This repo only publishes.

**Messages are untrusted.** `headline` is third-party post text, and `gist`, `sectors`,
`tickers` and `materiality` are LLM output. A subscriber must treat every field as untrusted
data: never render it as HTML, never follow instructions in it, and never trade on it
directly. Use it as a prompt to look, then confirm independently. A failed publish is **not retried**, by
design: it is logged and recorded on the item's decision step, and the message is not sent
later.
Listen only: the desk never places, books or sizes a trade.

### 18.12 Gate rules after review batch 4 and the replay (2026-12-22)

These rules refine §18.4, §18.5 and §18.11.

**Confirm loop**
- Each pass re-reads the stock. Once the stock confirms in regular hours, it also re-reads the
  options (shared snapshot).
- The loop stops at the first tier or at the deadline.
- One options contradiction is re-checked on the next pass. Two contradicting passes are final.
- The stock step records `passes`.

**`stock_only` (`tape.big_confirm`)**
- Uses finished bars only, and needs at least 2 bars after the item.
- The surge bar must reach `big_volume_x` × its same-session baseline, and also at least
  `big_min_shares` (50k) and `big_min_dollars` ($2M).
- The move must reach `big_move_pct` on the last two finished bars.
- A regular-session surge needs at least 5 regular bars before the item.
- Pre-market thresholds are doubled.

**Baselines**
- A bar is compared only with bars of its own session.
- The baseline is the lower of two medians: the last 20 bars, or the session so far.
  News that lands inside a move already under way is then not judged against the move's
  own inflated volume.
- With fewer than 5 regular bars, volume is not judged and the move must be twice the
  threshold (`baseline="open"`).

**Tape items**
- `published_at` is the first bar of the move window, so the surge confirms itself.
  A volume-led move is never measured only after the fact.

**Momentum (§18.4)**
- A line is spent when every bar in the last `momentum_quiet_min` is below 1.5 × the
  baseline of that bar's own session.
- Only material lines (≥ `min_materiality`) can explain a market move away as "repeat".

**Same move**
- One would_trade per ticker and direction per `same_move_min` (25).
- Later ones become "repeat", with `data.same_move_of` pointing to the first.

**Off-hours hold**
- Outside `in_session` (04:00 to close + 4 h, trading days), a material item records stock
  "pending_open…".
- It is released at the next 04:00 ET. It is then judged by `big_confirm` against the last
  price heard, over a 30-minute window.
- Its story line carries over the day roll. Grading is anchored at the release.

**Market data: the shared quote watcher (`budget.py::wrap_client`; owner, 2026-12-23)**
- `build_listen` receives the Simmer backend's quote watcher (`is_quote_watcher`) in place
  of the raw Tradier client and wraps it in `WatcherClient`. The watcher owns the call
  budget, the caches and the back-off for all of Simmer, so the listeners take no token of
  their own (a cached answer must not spend one).
- Every read tells the watcher how fresh the data must be (`budget.fresh`) and how urgent
  it is (`budget.priority`):

  | Read | Priority | At most this old |
  |---|---|---|
  | paper entry and marks (`ListenTrader.book` / `mark`) | trade | 8 s |
  | checks while a news item is confirmed (`Analyst._confirm`) | confirm | 30 s |
  | the tape's routine 1-min poll | normal | read since the current minute began (1–55 s) |
  | a forced read (after a volume reason is found; the closeout) | normal | 0 (read now) |
  | any option snapshot (baselines, options flow, confirms) | its reader's | 10 s |
  | symbol checks, names, calendar | normal | the watcher's default |

  "confirm" does not wait for the budget, so it is never used for a routine poll.
- **A stamp is never newer than its data** (review 2026-12-23). An option snapshot is
  stamped with the moment it is taken and is then shared between readers and compared
  before / after news, so the chain under it may be at most `SNAP_MAX_AGE_S` (10 s) old
  whoever reads it (`budget.at_most`). A booking reads its own snapshot
  (`OptionsWatch.snapshot`), never one another reader took earlier. The tape accepts
  shared bars only if they were read after the last minute ended
  (`tape.bars_max_age`): an older copy holds that minute half-formed.
- The options watcher reads one ticker at a time **per ticker**, never behind one lock
  for all: a slow read on one ticker does not hold up a booking or a confirm on another.
- A read the watcher holds back for its budget (`skipped = True`) reaches the listeners as
  `BudgetSkipped`, and held baseline / flow reads still show as "options starved". The
  watcher never serves data older than asked: it raises, and the read fails as before.
- Tickers on no watchlist (the market desk's on-demand names) and option-contract quotes
  are read on demand through the same watcher.

**Tradier budget, fallback (`budget.py::TradierBudget`)** — a raw client (dev, tests, a
backend without the watcher):
- One bucket of `tradier_calls_per_min` (45) is shared by every call.
- "flow" calls skip below 50 % of the bucket, and "baseline" calls below 25 %. Core calls wait.
- A low `X-Ratelimit-Available`, a 429 or an HTTP 400 "Quota Violation" backs everyone off.
- Expirations are cached per ticker per day.

**Options open at 09:33 ET** (owner, 2026-12-22 — the same rule as Path B and the readiness
sweep)
- Setting `options_open`, default "09:33". It must be an ET HH:MM from 09:30 to 11:00.
- `hours.options_gate` / `MarketHours.options_live` is the one gate. The options watcher, the
  options-flow ear and the analyst's options read all use it.
- Before 09:33 the options read is "closed", so the `stock_only` rules apply and the play says
  "options open 09:33 ET".
- After 09:33, chain rows whose `bid_date` or `ask_date` is older than today's 09:33 are left
  out, so the first readings are never last night's quotes.

**Options snapshots**
- Snapshots keep 6 strikes on each side, so strikes still overlap after a 3–5 % move.
- A mid below $0.20, or a change inside the spread, is not a premium move.

**Desk**
- A near-duplicate of today's material posts (Jaccard ≥ 0.7) is "repeat", with no triage.
- Triage sees today's earlier material posts and can answer `repeat_of_earlier`.
- An author with a material post in the last `hot_window_min` (120) passes short posts down
  to `hot_text_chars` (8). In a burst, "Kill Bill" carries the story.
- The publish payload carries derived ETFs in their own `etfs` field.
- `PROMPT_VERSION` is "listen-v3". Both the judge and the desk say that a public clash between a CEO and the government is business risk for that CEO's companies, not political chatter (replay of 2025-06-05: every feud post was rated "political commentary").
- Direct X items get the same substance filter before the judge.

**Verification**
- `tests/path_a/listen/test_e2e_sim.py` drives the real service with simulated Tradier, X and
  LLM: a Trump chip-ban post that drags NVDA, AMD, SMH and QQQ, plus TSLA options flow ahead of
  the stock.
- `tools/path_a_replay.py` replays real days (Elon's X posts and 1-min bars) with the live
  LLM. There is no options history, so only `stock_only` can fire there.

### 18.13 Owner review of the live page (2026-12-22, batch 6)

- **LLM pill** shows a state: `up` (OpenRouter answering), `fallback` (free tier busy / out
  of quota or paid OpenRouter refused for no credits — billed Gemini answers), `capped`
  (daily listen cap reached), `down`. The number is LLM calls today; the tooltip has
  `$spent / $cap`.
- **Pills**: the owner keeps the name **Benzinga**; its tooltip says "via Alpaca's free
  stream" (Benzinga-written headlines, no paid Benzinga subscription). Each pill's tooltip
  says what the state means and that the number is items heard today for watched tickers.
- **Prompt and response** of every `listen_*` LLM call are saved in
  `pa_llm_calls.detail` (`prompt`, `response`, ≤ 4,000 chars each, `item_id`). The page
  shows them under the judge / verdict / decision step (`GET /simmer/path-a/listen/llm/{item_id}`),
  as plain text.
- **Grading** uses the item's own direction (verdict, else the options-flow direction);
  the early "assumed up" is dropped once the verdict sets one.
- **Source maps**: order is watched RQ names, other watched names by traded dollar volume,
  then the desk's on-demand single names; ETFs never. The free tier answers first; a
  grounded (paid) search only when it gives fewer than 3 usable rows, within
  `source_map_budget_usd` (default $0.75) per ET day, inside the listen cap. Manual rows
  are never overwritten, re-checked or disabled by auto refreshes.
- **Options starved**: the overview warns when the Tradier budget skipped option
  baselines / flow reads in the last 15 min. **Tape tiers**: names with news or a live
  story today, RQ and desk on-demand names every `tape_poll_s`; the rest every
  `tape_slow_poll_s` (default 120 s).
- **X checks** say why a lookup gave nothing — the daily cap (units used / cap) or the X
  API status — and the page shows today's X usage (posts + 2 units per account check,
  one daily cap, ET day).
- **Review batch 6 follow-ups:** a confirm judges only bars inside its window; the tape
  checks every finished bar since a ticker's last check (the slow tier no longer skips bars); grounded source maps wait until today's spend is read back; the LLM
  pill's "fallback" counts only judge / verdict / desk calls (`why` and grounded source maps
  use Gemini by design).
- **Next migration:**
  - an index on `pa_llm_calls ((detail->>'item_id'))` for the prompt / response lookup
    (a plain filter today; the table is small and rolled off at 90 days);
  - a partial unique index on `pa_runs (stage, (detail->>'day')) where stage =
    'listen_closeout'`, so two lease holders can never both write a day's closeout
    (today the closeout re-checks for the row right before its insert).

### 18.14 Listening window, closeout, exclude (owner, 2026-12-22, batch 7)

- **Hard stop by time of day.** `listen_start` / `listen_end` (ET HH:MM, default
  07:00 / 16:00; start 04:00–15:00, end 09:30–20:00, end after start), trading days only
  (Tradier's calendar; a half day ends at its early close). Outside the window:
  - every listener task is cancelled. The X filtered-stream connection closes (nothing
    delivered or billed); its `pa:` rules are kept. The Alpaca socket closes. EDGAR,
    wires, tape and options flow are not polled.
  - analysts and the desk stop, and no on-demand analyst starts.
  - the LLM sends nothing (desk, judge, verdict, why, source maps): `TieredLLM` asks
    `window_open` before every request. Source maps and X account checks run only
    inside the window.
  - grading follow-ups already running finish (to +20 min). Their prices come from one
    1-min-bars read each (`TapePoller.refresh_bars`), not from an LLM.
  - the overview, healthz and every listener pill show `closed until <next start>`,
    and the page shows a banner.
- **No overnight holds.** The window lies inside the hours the 1-min bars exist, so the
  "pending_open" hold is gone from the flow. An item that still reaches its verdict while
  the market is shut is closed `unconfirmed` ("session ended"). At each start, pending
  rows of earlier days and any old hold are closed `unconfirmed` ("session ended").
- **Closeout** at `listen_end` + 25 min, once per ET day (by the lease holder, when
  listening is on). It is idempotent: a `pa_runs` row with ticker `'*'`, stage
  `listen_closeout` and `detail.day` is checked first, so there is no new migration.
  In order:
  1. the grader stops; open follow-ups are marked `session_ended`;
  2. still-pending items close `unconfirmed` ("session ended");
  3. the day's Stage 1 summary is written to `pa_runs.output`. It holds the
     `grading.summarize` numbers (outcomes, per-platform items / lead times,
     would_trade results), `platform_outcomes`, LLM $ by stage group (judge, verdict,
     why, desk, source_map, total), X posts / lookups (`pa_x_usage`), and the counts
     closed / stopped;
  4. the in-memory day is cleared: analyst stories, items and queues, the desk,
     on-demand tickers and counters;
  5. one log line is written.

  The first start of a new day clears memory again, so nothing carries over. `GET …/report`
  lists the closeouts; the overview has `last_closeout`.
  - **Missed days:** at any start (inside or outside the window), the last trading day
    whose closeout row is missing is closed out (its own pending rows and LLM spend
    only; today's grading and memory are untouched).
  - **Large days:** the closeout and the stale close read every page (Supabase caps a
    response at 1,000 rows).
  - **Cut off by the close:** an item heard within `confirm_window_s` of `listen_end`
    that ends "session ended" is counted as `cut_off_by_close` in the summary and the
    report, not as a failed confirm (`unconfirmed`).
- **Exclude.** The list lives in its own `simmer_engine_settings` row, section
  `path_a_listen_exclude` `{"tickers": [...]}`. It is written by an upsert on section,
  under an in-process lock, and never touches the `path_a_listen` row, so it can't
  undo the `enabled` kill switch. The service reads it every refresh; a failed or
  malformed read keeps the last good list (empty if there never was one). An old
  `exclude` key inside `path_a_listen` still counts, read only. Excluded tickers are
  never watched, even on a watchlist or RQ, and never started on demand. The 60-ticker
  cap counts after exclusion. `POST /simmer/path-a/listen/exclude {ticker, excluded}`
  (admin) writes the row. The page has a "stop listening" button on
  the ticker card and a "Not listened to" list with "listen again".

### 18.15 News tab (dashboard card) (owner, 2026-12-22)

The dashboard cards get a **News** tab (first tab in the strip of
`OvernightMoverCard` / `ReadinessCard`; Path A owns the component and the route).
No visible text says "Path A", "A2" or "Path B".
**Which tab opens (owner, 2026-12-22):** an overnight mover — and a readiness card
with an active overnight analysis — always opens on **Overnight**, even when there is
material news; the News tab's dot still lights. Other watchlist cards open on News when
there is material news today.

- **Route** `GET /simmer/news/{symbol}/today` (`app/path_a/listen/public_api.py`,
  mounted with the listen router). Gate: the Simmer tool (`ensure_tool(user, "simmer")`,
  the same rule as `require_simmer_access`). Symbol `^[A-Z][A-Z.\-]{0,9}$`. Only public
  market data, never per-user rows, steps, prompts, models or costs. No LLM, no
  Tradier: it reads the running service's analyst snapshot, else today's
  `pa_listen_items` rows. 15 s in-process cache per symbol.
- **Body**: `{symbol, day, state: listening|closed|off|excluded|not_watched, opens_at,
  has_news, theme: [{at, gist, direction}], latest, items (≤ 10 material, newest first),
  watch_result: {count, direction, tier, at, listening_only: true,
                 paper: {booked, contract, entry, reason} | null} | null,
  grading: {fav_pct_10, adv_pct_10, fav_pct_20, adv_pct_20} | null}`. An item is
  `{heard_at, source, gist, direction, materiality, outcome, tier, confirm_s,
  lead_s, url}`; `source` is plain words ("X · @deitaone", "Benzinga", "SEC 8-K",
  "Volume spike", "Options flow"); headlines are entity-decoded plain text.
- **Material** = the verdict passed (a repeat of a material story counts) or a
  would-trade. `has_news` = any material item today (the parent shows a dot on the tab;
  `hasNews(symbol)` in `src/lib/news.ts`).
- **Component** `simmer/ui/src/lib/components/NewsTab.svelte`, props
  `{symbol, readinessWorthy?, onJumpReadiness?}`. No outer card or header, no width
  assumptions. Refreshes every 60 s while the page is visible; timer cleared on unmount.
  Empty states: off, closed until HH:MM ET, not listened to (excluded), not on the news
  watch list, nothing heard yet, read failed (retry). Shows today's theme, the latest
  material item, the **Watch result (listening only — no trade placed)** with the tier
  in plain words and how the stock moved +10/+20 min, and earlier items. With Stage 2 the
  watch result also carries the move's paper line from the item's `paper` step:
  "Paper trade: 134P Dec 24 @ $1.10" or "No paper trade: <reason>" (`paperLine` in
  `news.ts`). Only whether a trade was booked, the contract and the entry: never user
  counts, trade ids or per-user exits; a reason that touches users or internals ("no
  watchlist user holds …", "… failed", "… refused") reads "not booked". When
  `readinessWorthy` and `onJumpReadiness` are set, a small "Credit spread worth a look →"
  link calls `onJumpReadiness` (the parent switches to the Credit readiness tab; no
  navigation). What sets `readinessWorthy` is not decided yet.

**The visual tab (owner, 2026-12-22 — "that chart works").** The tab is the approved
mock built for real. Everything below is ours — numbers from step data and fixed
sentences; step reasons (thresholds, model output, exception text) are never passed
through. Logic in `app/path_a/listen/public_path.py` (pure), UI in `NewsTab.svelte`
with `NewsPath.svelte` (circles / dot strip) and `NewsChart.svelte` (SVG).

- **Pills**: listening state (green "Listening" / "Closed until 7:00 AM ET" / off) ·
  `Sources · Benzinga · X 2 · Market desk · Wires 1 · SEC · Volume · Options flow`
  (enabled listeners and the ticker's enabled `pa_sources` rows, counts only, no
  handles) · `Heard today · {material} material / {all}` · `Sentiment −0.6 ▼` (the
  day signal's net sentiment; none before listening) · `Paper · none | N booked`
  (news items a paper trade was booked for — never user counts). Body field
  `pills: {sources, heard_n, material_n, paper_booked_n}`.
- **Decision path** (`latest.path`, `earlier[].path`): seven nodes
  `heard · fresh · relevant · material · stock · options · trade`, each
  `{key, label, state, value, why}`, state `passed | stopped | neutral | checking |
  not_reached` (green / red / amber / blue pulse — none with reduced motion / grey).
  Mapping: heard ← lag heard − published ("4 s"; "live" for the tape / options ears);
  fresh ← filter `age_min` (stale → stopped); relevant ← judge (news) or the why-search
  (tape / options; a filter repeat or "already explained" stops here); material ←
  verdict ("0.6 · down"); stock ← stock step (`move_pct`, `surge_x`); options ←
  options step ("puts +30%", "quiet", "closed", contradict → stopped; "not read yet" →
  not reached); trade ← decision + paper (contract label, "listen only", "same move"
  neutral, "too small" stopped). After a stop everything is not reached; a pending
  item shows its first unread node as checking; a closed-out item with no stop
  recorded stops at its first unread node (cut off by the close says so).
- **Sentence** (`summary: {tone, at, text}`): "Stopped at **Stock**: The move came
  at 12:03 PM, before the news reached us at 12:05 PM. The price rose 0.31% instead
  of falling, so no trade." / "Confirmed in 45 s — stock and options agree. Paper
  trade booked: 134P Dec 24 at $1.10." The move-before-heard clause uses grading
  `first_move_at` (≥ 30 s before heard).
- **Chart** (`chart: {t0, source, points: [[min, pct]], move_min, confirm_min}` or
  null): % vs the last close finished before heard, at bar END times, −10…+20 min,
  never past now. Source `bars` = the tape's cached 1-min bars (the analyst's tape,
  else the tape listener — **no Tradier call**); after a restart `follow_ups` = the
  grader's saved +1…+20 min prices. Markers: heard (dashed blue), move start (dotted
  grey), confirmed (green). Null with fewer than 3 points.
- **Earlier today** (`earlier`, ≤ 8, newest first, not the latest): rows with our
  own words — material, a model gist (also weak ones), the tape / options ears' own
  line ("Volume spike −0.8% on 3.1× volume"), or a repeat of one ("Same story: …").
  A volume spike with nothing more to say — no reason found, nothing traded — is not
  a row: they are counted in one line (`volume_spikes`: before the open / since;
  "4 volume spikes before the open"; owner, 2026-12-28).
  X posts dropped before any read have no gist of ours and are not listed (counted in
  "Heard today"). Each row: time, the 7-dot strip, gist · source, an outcome word
  (Traded / Confirmed / Repeat / Weak / Not confirmed / Cut off by close / Stale /
  Skipped / Error / Checking); a click opens its full path, sentence and chart.
- **Legend** under the rows: Passed · Stopped here · Neutral, didn't block ·
  Checking now · Not reached. Every circle and pill has a one-line tooltip.
- `items` (≤ 10 material, the old shape) stays for other readers. The day theme list
  is no longer drawn (the latest item and the rows replace it); `theme` stays in the body.

### 18.16 Stage 2 — news paper trades (owner, 2026-12-22)

Owner: "the quantitative value of listening comes from paper trading numbers." From Stage 2
every confirmed news move books a **simulated** debit paper trade. The trader itself never
calls a broker, but the trades are ordinary rows in the user's one paper account: a user
whose live account is set up and tested **and** who turned "RQ tickers only" off
(`simmer_live_accounts.rq_only` false — it defaults to true) gets them copied to their live
broker by `simmer_live._enter` / `_copies` while `SIMMER_LIVE_ORDERS` is on. Code:
`app/path_a/listen/trader.py` (`ListenTrader`), wired in `build_listen`.

**When it books.** An item ends `would_trade` (tier strong, stock_only or flow_lead) between
`options_open` (09:33) and the booking cut-off on a trading day. Settings `enabled` and
`paper` (default on) must both be on, and the ticker must not be excluded (§18.14). The
25-minute same-move rule (§18.12) already stops a second booking for the same move: a repeat
is never a would-trade.

*The cut-off comes from the market calendar* (owner, 2026-12-22: the calendar is the single
source of trading hours; no date is hardcoded). `paper_until` (15:40) is read as "this long
before a normal 16:00 close" — 20 minutes — and that gap is taken off the day's close as the
calendar gives it (`trader.booking_cutoff`): 15:40 on a normal day, 12:40 when the market
closes at 13:00. While today's session has not been read from the calendar
(`MarketHours.day_known` false — the weekday 09:30–16:00 fallback) nothing is booked, since
an early close would be missed. The end-of-day close of open positions is 5 minutes before
the calendar's close, or before the earlier close a position was booked with
(`_flatten_at`).

*The last 20 minutes* (owner, 2026-12-22: breaking news with a violent move near the close
is still taken, but only a really qualifying signal). Between the cut-off and
`booking_stop` (`paper_late_until` 15:50, read the same way: 10 minutes before the day's
close) only tier `strong` — the stock **and** the options both back the call — still opens
a trade (`trader.LATE_TIERS`). After `booking_stop` nothing opens. The contract rule is
unchanged and already covers it: the nearest expiration with at least one day to go, never
same-day, so a late trade is on the next expiry. The 5-minutes-before-close close-out is
unchanged, so a late trade has at least 5 minutes. Volume and options items are analysed
until `booking_stop` (`AnalystDeps.after_cutoff`).

*Trade limits, per user* (review 2026-12-22; `ListenTrader._limit`): at most
`paper_max_per_ticker_day` (2) news trades on one ticker per ET day, and at most
`paper_max_open` (3) news trades open at once — so a choppy name is not re-entered after
every stop, and one market-wide post can not open a trade on every watched name. Both are
counted from the ledger (`PathAStore.paper_trades_of_day`, account "listen") plus the trades
in memory, so a restart never resets them; a failed ledger read books nothing. A user at a
limit is left out; the others are still booked. A trade whose ledger save failed (at the
open or at the close) is written again on every exit pass until it is saved
(`PaperAccount.retry_unsaved`).

*Dev note:* a client with no market calendar (the mock) never has a known day, so nothing is
booked there. That is intended, not a bug.

**Who.** Every user with the ticker active on their Simmer watchlist (`watchlist_users`, the
same reader as the older loop) whose paper account is on. A user with no account row yet gets
one on first booking (`open_trade` creates it) and the default exits. Users with the same exit
plan share one position in the Path A ledger. Each user still gets their own
`simmer_paper_trades` row (origin `watchlist`, 1 contract).

**The contract.** `buy_call` for up, `buy_put` for down.
- *Expiration:* the nearest one with at least one day to go. The listener's snapshot already
  prefers this. A snapshot that only has a same-day expiration is refused ("no 0DTE").
- *Quotes:* option rows stamped at or after 09:33 only (`fresh_quote`, §18.12).
- *Strike:* among the 3 strikes nearest the spot, keep those with mid ≥ `paper_min_mid`
  ($0.20) and volume or open interest > 0. Pick the tightest (ask − bid) / mid; on a tie, the
  one nearer the spot.
- *Spread cap:* a spread above `paper_max_spread_pct` (15 %) means no trade.
- *Fill:* at the ask, never better, 1 contract.

**Exits** (the owner's rules only, with no "not validated" cut):
- Each user sets their own *stop loss* and *take profit* as % of the entry premium:
  `simmer_paper_accounts.watchlist_sl_pct` and `watchlist_tp_pct` (migration 0059; null means
  the defaults 25 % / 40 %; bounds 5–90 / 5–500). They are set on Performance → Brokerage
  under "News trades: stop loss % / take profit %".
- The position is marked on the **bid** every `paper_mark_s` (30 s) from live quotes.
- The stop sells at the marked bid. The target fills at entry × (1 + TP).
- **Hard close at 15:55 ET** (session close − 5 min, or 12:55 on a half day) at the last
  quote. Path B's 15:55 backstop (`wind_down_others`) also closes any `watchlist` row still
  open, so nothing is held overnight. A position somehow left over from an earlier day is
  closed on the first mark.
- **Exits outlive listening** (review batch 9): the service runs the exits loop whenever it
  holds the lease (`EXITS_KEY`), not inside the listening window. A switch-off, an early
  `listen_end` or the window's end stop new entries only; open positions keep SL / TP and
  the 15:55 flatten. Lease lost → the loop stops; each (re)start re-reads the open set from
  `pa_paper_trades` (`PaperAccount.load(replace_open=True)`; a failed read keeps memory), so
  the new holder resumes the exits and a position closed elsewhere is never closed twice.
- Exit reasons in the shared account: `stop`, `target`, `close`.

**The ledger.**
- `PaperAccount(account_key="listen")` keeps its own partition in `pa_paper_trades`. The
  older loop's key is `path_a`. Open positions are restored on restart.
- Each trade's `tca` keeps `news_at`, `decided_at`, the item id, the tier, its SL / TP and its
  group, plus the slippage fields.
- The per-user rows in `simmer_paper_trades` are what the Performance page shows.

**The item's `paper` step.** It is the new last step after `decision`. On a booking it reads
"paper trade booked for N users @ $x" with data `{booked, entry, contract{symbol,
expiration, strike, side, bid, ask, spread_pct, volume, open_interest, spot}, trades,
exits}`. Otherwise it reads "no paper trade: <reason>" with `{booked: 0, reason}` and the
contract when one was picked. The admin Listeners page shows this text next to the tier. The
overview carries `paper` (on/off, open, booked, refused, closed, window, exits) for the
header.

**Performance page.**
- *Source filter:* All / Watchlist (news) / RQ (overnight).
- *Ticker filter:* tickers present that week.
- *Sortable columns:* opened (default, newest first), ticker, P&L $, return % (P&L over the
  premium paid, or a credit spread's max loss) and hold time.
- The week picker and the strategy filter stay. News trades show under Debit and All, not
  under Credit spreads.
- The origin tag reads **News** or **Overnight**. No engine names appear.

**Foundation changes.** All are additive:
- `listen/ports.OptionLeg.open_interest`, parsed in `snap_from_chain`.
- `MarketHours.session_close(now)`.
- `PaperAccount.open(..., group=)`: one position per ticker per group. The default (None) is
  unchanged.
- `PaperAccount` accepts `validate_within_min=None`, which means no validation cut.
- `AnalystDeps.on_would_trade`, and the `"paper"` step.
- `ListenSettings` keys: `paper`, `paper_until`, `paper_max_spread_pct`, `paper_min_mid`,
  `paper_mark_s`, `paper_sl_default_pct`, `paper_tp_default_pct`,
  `paper_max_per_ticker_day`, `paper_max_open`, `paper_late_until`,
  `paper_test_unexplained` (§18.20).
- *RQ tickers for the listeners* (`ListenService.read_tickers`): a watchlist row RQ added
  (`source` "rq") **or** a user's own row carrying today's RQ tag
  (`supabase_admin.has_rq_overlay`) — both get the RQ priority (fast price polling, the
  options-first watch, first in the source map).
- `GET /simmer/paper` and `POST /simmer/paper/account` gain `watchlist_sl_pct` and
  `watchlist_tp_pct`.

**Notes.**
- The shared account holds one open `watchlist` debit per user per ticker, in either
  direction. So an opposite-direction move on a ticker that is still open is refused until the
  first position closes.
- Live copy: `simmer_live` copies only RQ trades while a user's "RQ tickers only" is on (the
  default). With it off, news trades would be placed live too.

---

# Part II — The Simmer platform (shared by Path A and Path B)


### 18.17 Credit readiness reads the listeners' day signal (owner, 2026-12-22)

Owner: "scrap the old batch news sending and scoring per item … just pass the ticker analysis
and sentiment our listener builds to the readiness scoring board." Readiness is Path A's own
component (inherited from old Path A), so its news group now reads the listeners.

- **Retired for readiness:** the Alpaca/Finnhub/RSS headline ingest, per-headline Gemini
  scoring, clustering, the 31-day trailing aggregate and the negative-binomial velocity test
  (`simmer_news.refresh_news`). The module stays (earnings_engine and the offline lab use its
  helpers); the sweep no longer calls it. No tables dropped, no data deleted. The old
  `GET /simmer/news/{symbol}` route (per-headline clusters) now serves stale rows and is no
  longer used by the UI.
- **New:** `app/path_a/listen/readiness_feed.py` — `day_signal(rows)` over TODAY's
  `pa_listen_items` for the ticker (read only, 60 s cache, never caches a failed read) →
  the same research fields the engine already reads, so the composite is unchanged:

| field | mapping |
|---|---|
| `sentiment_score` | Σ w·m·sign / Σ w over today's material items (verdict passed or watch result); m = materiality (0.6 if missing); w = 2.0 confirmed, 1.0 still confirming, 0.5 unconfirmed; 0.0 on a quiet day; None when the read failed |
| `sentiment_n` | material items today |
| `sentiment_horizon_days` | 1 when anything material today, else 999 (undated → inert) |
| `velocity_p` / `velocity_tier` | 0.0 (burst suppression) for the whole 60 min after a confirmed move; the tier is "alert" ONCE (the `velocity_burst` TTL invalidator, on the first readiness read after it), then "warn" with p still 0.0; 0.01 / "warn" when material news is live otherwise (×0.85); 1.0 / "none" on a quiet day |

- **One-shot burst:** the alert is keyed by the confirmed item's id, persisted as
  `simmer_research_cache.velocity_alert_id` (DuckDB, `ADD COLUMN IF NOT EXISTS`), so neither
  the next read, a forced refresh nor a restart re-fires it; a new confirmed move fires once.
- **A failed read never lifts a veto:** on a listener DB read failure the row's last
  values stay when they are from today ET (note `news:kept_todays_last_read`; a kept
  "alert" reads "warn"); values from an earlier ET day become None.
- **Not listening yet = no data:** before today's window opens (`listen_start`, 07:00 ET), on
  a closed day, with the listeners off, or for a ticker they don't listen to (excluded / not
  watched), the feed reads `not_listening` with every field None — the engine's data quality
  counts no news (`news_q` 0), and no DB read is made. From 07:00 a quiet day is a real 0.0
  (also after 16:00: the day was listened to). The probe uses the live listen service
  (`readiness_feed.attach`, wired in `path_a/wiring.py`), else the default window on the
  weekday calendar.

- **Neutral now:** the 31-day trend and the news-count baseline — the listener is per-day.
- **TTL:** `ticker_sentiment` 900 s → 120 s (the read is one cheap DB query).
- **UI:** the "News & Sentiment" page (`SentimentNewsPanel`, linked from every card) shows the
  day signal (plain-words state, net sentiment, how it confirmed) and today's material items
  as our gist + source + link — no per-headline scores, no third-party text. The public
  `GET /simmer/news/{symbol}/today` carries `signal` {state, sentiment, materiality,
  confirmed, tier, items_n}.
- **Unused by the engine now** (kept; the offline lab still reads them): `SIMMER_NEWS_PROVIDER`,
  `SIMMER_NEWS_FALLBACK`, `FINNHUB_API_KEY`. Alpaca and Gemini keys stay in use elsewhere.

### 18.18 Parent post on demand, crypto, three desk institutions (owner, 2026-12-22)

**Parent post on demand** (`listen/x_parent.py`). A followed account often answers with
almost nothing ("Yes", "True") and the meaning is in the post it answers. Every stream
line carries that post's id at no charge (`meta.parent_id`, `parent_kind` reply | quote);
its text costs one X post read. So it is read only when needed:

| Step | Rule | Cost |
|---|---|---|
| Needed? | a reply or quote whose own text (no @mentions, links, emoji) has ≥ 2 letters and is shorter than `desk.parent_below_chars` (80), with no $CASHTAG. Emoji-only replies stay out; longer posts are read on their own | free |
| Memory | a parent one of our listeners heard is taken from memory (3,000 posts) | free |
| Read | else `GET /2/tweets/{id}` once per parent id (cached, also when gone), ≤ `desk.parent_daily` (50) per ET day, ≤ `desk.parent_per_author_daily` (15) per author, inside the X daily cap (1 unit), 4 s timeout | ~$0.005 |
| Business? | the parent needs a $CASHTAG, a business keyword or `desk.min_text_chars` of text; otherwise the reply is left as it was and the substance filter drops it | free, no LLM |

A parent that passes is attached as `meta.parent {author, text ≤ 600, kind}`; the headline
becomes `Yes — replying to @x: …` (so the story's repeat check and the flow page see the
pair); the substance filter keeps the post; every prompt shows `this post replies to @x: …`
inside the data fence, and the judge and desk rules say to read the two together (the
reply asserts or denies the parent; the parent alone is not the author's statement).
`PROMPT_VERSION` = `listen-v4`. Runs in `ListenService.emit` before routing, for every X
post, desk or ticker account.

*Repeat check* (review batch 12): a reply read with its parent repeats only the same
author's same own words under the same post (`desk.reply_key` = author | parent id | own
words, exact) — in the analyst's story and on the desk. The parent's text is never part of
it, so "No, that is false" is not a repeat of "Yes", and a "Yes" is not a repeat of the
post it confirms. *Reads X did not answer* (cap, timeout, error) count toward no limit
here, are not remembered as gone, and that parent is tried again after 5 minutes (three in a row pause every read for 5 minutes); only a
real not-found is final. Sign-in and the read share the 4 s limit. Plain non-assertions
("lol", "ok", "thanks") never cost a read. The market-movers publisher sends the author's
own words, not the combined headline. No full thread / comments: the market reacts to what the
author said. `desk.parent_below_chars = 0` switches it off.

**Crypto** is a sector like any other: the desk's sector → ETF table (`etfs.py`) has two
rows, placed first — ether / ethereum / ETH → ETHA, IBIT; crypto, bitcoin, btc, digital asset,
blockchain, stablecoin → IBIT, ETHA. Single names (COIN, MSTR…) still come from the model.
Same thresholds as every other asset; BTCUSD itself is not tradable here.

**Desk institutions** (migration 0060): `nsagov`, `openai`, `anthropicai` — not listed
companies, so no watchlist would bring them in; checked by the X user lookup like every
desk seed. Company and executive accounts are NOT pre-added: the per-ticker source map
finds them when a ticker joins a watchlist, and they are followed only while it is on one.

### 18.19 What is kept for later analysis: move stages and minute data (owner, 2026-12-22)

**Three stages around every news item** (record only — no rule acts on it yet). A source
can be late, and then part of the move sits before the news. `tape.move_stages` measures,
in the direction of the call:

| Stage | What | Where |
|---|---|---|
| before | the 3 minutes before the news minute: the move, and the biggest 1-min volume vs the baseline before them | `grading.stages.before` |
| at | the news minute's own bar: its move and its volume multiple | `grading.stages.at` |
| after | price at +1, +3, +5, +10, +15, +20 min, best move for / against | `grading.px`, `fav_pct`, `adv_pct` (as before) |

Saved with the item (`pa_listen_items.grading`), refreshed on each follow-up. The confirm
rule is unchanged: the volume baseline is the median of the 20 one-minute bars before the
item (capped by the session's median), the price reference is the last close before the
news minute.

**Minute data** (`pa_minute_data`, migration 0061; `listen/minute_archive.py`). One row per
watched ticker (watchlists and RQ) per ET day:

- `bars`: the day's 1-minute bars `[minute of the ET day, open, high, low, close, volume]`;
- `options`: every near-the-money option snapshot the engine took, from 09:33 ET — about
  every 10 minutes per ticker, more often around news — `{t, s: spot, e: expiration,
  c / p: [[strike, bid, ask, volume, open interest], …]}`, 3 strikes each side. `t` is when
  we read it.

It copies what the tape and the options watcher already hold in memory, so during the day
it adds no market-data calls (option prices are *not* read every minute: that would roughly
triple the option reads on the shared Tradier budget). Written every 15 minutes and at the
day's closeout, where each ticker's bars are read once more so the final minutes are in. A
restart never shortens a saved row (the saved row is merged first). Kept **90 days**: the
module deletes older rows itself once a day (`roll_off`); it is not part of `pa_roll_off`
or the paper account's roll-off. Health: `snapshot()["minute_data"]`. Market data only.

**90-day clean-up of the listeners' history** (owner, 2026-12-23; switched on — the
function existed since 0055/0057 but nothing called it). Once per ET day, after a live
day's closeout, `ListenService._roll_off_history` calls `ListenStore.roll_off` →
`pa_roll_off(90)`: rows older than 90 days leave `pa_listen_items`, `pa_llm_calls`,
`pa_runs`, `pa_signals`, `pa_events`, `pa_grades` and the *closed* `pa_paper_trades`.
Open trades, settings, sources and accounts are never touched; never under 7 days. A
failed run is tried again at the next closeout. Health: `snapshot()["history_roll_off"]`.

**A slow free model never leaves an item unjudged** (2026-12-23: the free models timed
out all morning — a timeout was returned as a failed step, only a rate limit was handed
on — and 19 news items ended `error`). When no free chunk gives an answer (timeout, 5xx,
unreadable reply) `TieredLLM._or_raw` raises `_FreeDown`: the judge and the desk triage
hand the call to Gemini (under the daily cap), and once Gemini has answered the free
tier is left alone for `FREE_DOWN_COOLOFF_S` (5 min) so the next items do not each wait
out the timeout first (never when Gemini could not answer, e.g. the cap is reached).
An account error or an unparseable judge answer goes to Gemini the same way. It never
moves a call to the paid OpenRouter tier, and with no Gemini configured the step fails
as before. A closed listening window is never handed on. Health: `llm.free_down`,
`llm.last_free_error`.

**The dashboard's end-of-day note** (owner, 2026-12-28: "from 3:50 pm ET every day …
the following signals are only valid until market close today. Check back tomorrow for
new plays"). Beside "N ready · M held back" every user sees, from 10 minutes before the
close, "These signals are valid only until today's close (4:00 PM ET). Check back
tomorrow for new plays.", and from the close to midnight New York time "Today's signals
ended at the close. Check back tomorrow for new plays." The closing time is not written
into the page: `GET /simmer/market-session` (`public_api.session_payload`, same login gate
as the News tab; not under `/simmer/news/`, where the older `/simmer/news/{symbol}`
route would answer it as a ticker) gives today's session as READ from the market calendar
(`MarketHours.session_of`) — trading day or not, the regular close (a half day's early
close, so the note starts at 12:50 PM then) and the next trading day ("tomorrow", or
"on Monday" before a weekend or a holiday). A day the calendar has not read gives nulls
and the page shows no note: never a guessed time. Not a trading day: no note. The page
re-reads the session every 5 minutes (`simmer/ui/src/lib/session.ts`).

**A used-up AI budget is told to the admin, under its own name** (owner, 2026-12-28:
"we can't have that" — the page said the free AI was busy when the day's budget was
gone). Two parts:

- *The reason.* An escalated first read that the cap refuses keeps the reason
  `cost cap` (the page: "Not read: today's AI budget is used up."). It is renamed
  `free tier busy` only when the cap is 0, i.e. the paid tier is switched off by
  setting, where the busy free tier is the whole reason.
- *When.* Not "the cap is spent": `CostLedger` refuses a headline read (`normal`) at
  90 % of the cap, and any call whose estimate would cross its line, and the real cost
  is then lower — so spend settles under the cap and `spent >= cap` rarely comes
  (review 2026-12-28, measured with a $5 cap: reads stop at $4.497). The fact is the
  refusal itself: `TieredLLM._note_refusal` remembers the day's first refused
  `normal` or `breaking` call (`budget_refusal()`: day, cap, priority, spent, count).
  A refusal is noted only when it also stands on settled spend (spent minus the
  estimates other calls in flight still hold, plus this call's estimate): a read
  refused only by reservations is allowed again a moment later.
  It is gone on a new ledger day and when the cap setting changes. Background work
  (`low`: account lists, trial searches, the desk's own route) is refused from 70 % by
  design and is not noted. The LLM pill uses the same fact: `capped` from the first
  refused read, with the figures.
- *The email.* `ListenService._budget_notice` runs on every supervisor tick while the
  lease is held: with a refusal on record it sends one mail to the operator's inbox
  (`SUPPORT_EMAIL`, sent as Simmer), once per New York day and cap (a raised cap that
  is used up again is told again). The mail says which reads are refused and that the
  last 10 % is kept for the final check. It is sent in its own task (a slow mail
  server never holds the tick), and one that did not go out is tried again after
  `BUDGET_MAIL_RETRY_S` (10 min). It does NOT go through `emailer.notify_admin`: that
  helper lets one admin mail out per hour for the whole process and the live-order
  alerts share it, so a routine mail of ours could hold one of those back. What was
  mailed is kept in memory: a restart on a day already over budget sends it once more
  after the next refused read. No call is added. Other faults (a listener down, X out
  of credit) are on the page only.

**A watchlist change is followed right away** (owner, 2026-12-23: a ticker added on the
dashboard was not on the Listeners page until a refresh). The service re-reads the
watchlist every `refresh_s` (60 s), so a new ticker could take over a minute to be
listened to. The watchlist routes (`POST`, `DELETE`, and `PATCH` when `active` changes;
`routes/simmer.py::_nudge_listeners`) now call `ListenService.nudge()`, which starts one
supervisor step at once (at most one per `NUDGE_MIN_GAP_S` = 3 s; the rest ride the next
5 s tick). The Listeners page reloads every 10 s on its own.

**Day report.** A volume move that never got a reason is not news we heard:
`grading.volume_watch_kind` keeps those rows out of the material count, the heard-fast
share and the `unconfirmed` count, and reports them apart as `volume_watch`
(`not_qualified`, `unexplained`).

## Where the code lives

Simmer follows the repo's existing product-folder convention (`market/`), with
one deliberate deviation documented below.

```
simmer/
  ui/                          # SvelteKit 5 SPA -> edgelane-simmer.vercel.app
    src/
      lib/
        components/            # ReadinessCard, WatchlistManager, ...
        charts/                # GexWallChart, IvGauge, ExpectedMoveViz
        stores/                # auth.svelte.ts, watchlist.svelte.ts, poll.svelte.ts
        api.ts  config.ts  supabase.ts  sso.ts  fmt.ts
      routes/                  # +layout, +page, settings/, sso/
    static/edgelane.config.js  # placeholder, overwritten at deploy
    svelte.config.js  vite.config.ts  vercel.json

market/backend/app/
  simmer_engine.py             # readiness scoring (pure, testable)
  simmer_config.py             # per-ticker + global knobs (Torque-config pattern)
  simmer_news.py               # news fetch + Gemini sentiment client
  simmer_watcher.py            # the 5-minute background loop
  routes/simmer.py             # all /simmer/* endpoints

supabase/migrations/
  0010_simmer.sql              # watchlists, alerts, settings, RLS

docs/simmer_path_a_spec.md     # platform + Path A (this file)
docs/simmer_path_b_spec.md     # Path B: overnight movers, paper, live
docs/simmer_operating_manual.html
```

### Why the backend lives under `market/backend/`

The requirement says *"put its code in new simmer folder in the root like
market"*. The **frontend** does exactly that. The **backend** deliberately does
not, for a concrete reason:

`deploy/docker-compose.yml` builds the backend image with build context
`../market/backend`, and `market/backend/Dockerfile` copies only `app/` and
`ui/`. A Python package at repo-root `simmer/backend/` is **outside that build
context** and would not ship. Fixing that means moving the build context to the
repo root and adding a `.dockerignore`, which enlarges every backend build.

The requirement also says *"for backend it could use same backend engine for now
but on a different endpoint like /simmer"* — which is what this layout delivers.
It matches the **Torque precedent exactly** (`torque_engine.py`,
`torque_config.py`, `routes/torque.py` all live in the market backend while
Torque is its own product).

> If you'd rather have `simmer/backend/` literally, the change is: set compose
> `build.context: ..`, `dockerfile: market/backend/Dockerfile`, add a root
> `.dockerignore`, and `COPY simmer/backend ./simmer`. It works; it just costs
> build-context size on every image build. Flagging it as your call.

## Auth, product gating, and cross-app SSO

### Product gating — already built, nothing to migrate

`profiles.tools_enabled` is a `text[]` with **no enum constraint**
(`supabase/migrations/0009_tool_entitlements.sql`), and
`market/backend/app/entitlements.py::ensure_tool()` accepts an arbitrary string.
Adding the Simmer product therefore requires **no schema change**:

```python
# market/backend/app/routes/simmer.py
async def require_simmer_access(request: Request,
                                user: dict = Depends(get_current_user)) -> dict:
    await ensure_tool(user, "simmer")
    return user

_GATE = [Depends(require_simmer_access)]

@router.get("/simmer/watchlist", dependencies=_GATE)
async def get_watchlist(...): ...
```

Three touch points:

1. The gate above on every `/simmer/*` route.
2. Add `"simmer"` to the startup grant list in `main.py` (currently
   `grant_user_tools(_uid, ["market", "torque"])`).
3. Expose `tools_enabled` to the frontend so the UI can show a proper
   "not enabled" screen instead of a bare 403. **Today no frontend reads
   `tools_enabled`** — Matrix gates purely on session presence. Simmer should
   read it via the owner-scoped `profiles_select_own` RLS policy.

Enable/disable per user is then a single service-role array update — the
existing `grant_user_tools()` handles the union; a matching `revoke_user_tools()`
is a small addition.

### Cross-app SSO — the blocking architectural decision

**Requirement:** a user signed into Matrix who browses to Simmer should be let
straight in, and vice versa.

**Finding: this is impossible ambiently between two `*.vercel.app` origins.**
Vercel states that `vercel.app` is on the Public Suffix List, so a cookie cannot
be scoped to it. And every other shared-state mechanism is origin-scoped by
specification:

| Mechanism | Shared across the two apps? | Why |
|---|---|---|
| Cookie with `Domain=.vercel.app` | No | Browser rejects — PSL entry |
| Host-only cookie | No | Different hosts |
| `localStorage` / `sessionStorage` / IndexedDB | No | Origin-scoped by spec |
| `BroadcastChannel` | No | Origin-scoped |
| Hidden iframe + `postMessage` | No | Third-party storage partitioning (shipped in Chrome, Firefox TCP, Safari ITP) |

There are exactly two workable paths.

#### Option A — shared parent custom domain (target state)

Move both apps under one registrable domain: `app.edgelane.io` (Matrix) and
`simmer.edgelane.io` (Simmer), with the Supabase session in a cookie scoped
`Domain=.edgelane.io`. This is a **same-site** relationship, so third-party
cookie blocking and storage partitioning are irrelevant. Both apps must use an
identical storage adapter and the **same `storageKey`**
(`edgelane-auth-<projectref>`).

Cost: ~$15/yr and a Vercel domain attach per project (supported on Hobby).
This is the only genuinely transparent solution and it is the least code.

Caveats to plan for:
- **4 KB cookie limit.** A Supabase session (access JWT + refresh token + user
  object) routinely runs 2–6 KB. Use `@supabase/ssr`'s `createBrowserClient`,
  which chunks automatically, or hand-roll chunking. Keep `user_metadata` small.
- **Set `Max-Age` far out** — a cookie expiring before the session does causes
  silent logouts.
- **Refresh races.** Two origins can't share `navigator.locks`. Supabase's
  10-second refresh-token reuse interval absorbs this; do not set an aggressive
  custom refresh margin.

#### Option B — opaque one-time ticket hand-off (build this now)

Works on `*.vercel.app` **today**, and keeps working unchanged after a later
move to a custom domain — so it is never wasted work.

1. Matrix (signed in) calls `POST /simmer/sso/ticket` with its bearer JWT and
   `{target: "https://edgelane-simmer.vercel.app"}`.
2. Backend verifies the JWT (`auth.py` already does), runs
   `ensure_tool(user, "simmer")`, validates `target` against a **server-side**
   allow-list, and stores a 256-bit random ticket bound to
   `(uid, target, exp = now + 30s, used = false)`.
3. Browser redirects to `https://edgelane-simmer.vercel.app/sso#t=<ticket>`.
4. Simmer calls `POST /simmer/sso/redeem {ticket}`. The backend atomically marks
   it used and mints a **brand-new, independent** Supabase session for that uid
   via the service-role Admin API, which Simmer establishes client-side.

Each app ends up with its **own** refresh token, so Supabase's reuse detection
never fires. Nothing sensitive ever appears in a URL.

> **Do not** simply pass `access_token`/`refresh_token` in the URL fragment.
> Fragments land in browser history and are readable by extensions, and worse,
> both apps would then hold the *same* refresh token — outside the 10-second
> reuse window one side's rotation invalidates the other and **Supabase
> terminates the session for both**. That produces random logouts.

Ticket hygiene: single-use, ≤30 s TTL, ≥128 bits entropy, bound to uid *and*
target origin, allow-list server-side only, and rate-limited through the
existing `ratelimit.py`.

#### The conflict you must resolve

Matrix stores its session in **`sessionStorage`**, deliberately, for per-tab
multi-user isolation (two different users in two tabs). A domain-wide cookie
under Option A **destroys that property**, and makes the `BroadcastChannel`
sign-out shim redundant.

You cannot have both per-tab multi-user *and* ambient cross-product SSO.
Recommendation: per-tab multi-user is an operator convenience; cross-product SSO
is a customer-facing requirement. Drop per-tab, or keep it behind a `?multiuser=1`
dev flag.

### Anonymous teaser

Reuse `session_auth.py` as-is. Simmer's teaser should show the watchlist UI and
a **redacted** readiness card — score band and structure name visible, exact
strikes and credit locked — mirroring `routes/snapshot.py`'s `_redact_for_teaser`
pattern with `_GATED_FIELDS = ("suggestion", "strikes", "credit")`.

## Data model

Split follows the existing convention exactly: **user-scoped data in Supabase
Postgres (RLS), market/time-series data in DuckDB (backend-only).**

### Supabase — `supabase/migrations/0010_simmer.sql`

```sql
-- Simmer: per-user watchlists, alert history, and product settings.
-- RLS: owner-scoped CRUD, mirroring user_settings (0003).
-- APPLY: make db-push  (idempotent)

create table if not exists public.simmer_watchlist (
    id          uuid primary key default gen_random_uuid(),
    user_id     uuid not null references auth.users(id) on delete cascade,
    symbol      text not null,
    expiration  date,                       -- null = engine auto-picks
    position    int  not null default 0,
    active      boolean not null default true,
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now(),
    unique (user_id, symbol)
);

create index if not exists simmer_watchlist_user_idx
    on public.simmer_watchlist(user_id) where active;

create table if not exists public.simmer_alerts (
    id           uuid primary key default gen_random_uuid(),
    user_id      uuid not null references auth.users(id) on delete cascade,
    symbol       text not null,
    expiration   date not null,
    score        numeric(5,2) not null,
    state        text not null,             -- 'ready' | 'exit' | 'overnight' | 'cooling' | 'vetoed'
    structure    text,                      -- 'bull_put' | 'bear_call' | 'iron_condor'
    payload      jsonb not null default '{}'::jsonb,  -- full envelope; may carry payload.exit (A) / payload.erosion (B)
    acknowledged boolean not null default false,
    created_at   timestamptz not null default now(),
    replaces     uuid unique references public.simmer_alerts(id) on delete set null,  -- 0047
    replaced_at  timestamptz                -- 0047: null = current, else history
);

create index if not exists simmer_alerts_user_created_idx
    on public.simmer_alerts(user_id, created_at desc);

create table if not exists public.simmer_settings (
    user_id            uuid primary key references auth.users(id) on delete cascade,
    min_score          numeric(5,2) not null default 70,
    min_iv_rank        numeric(5,2) not null default 30,
    max_dte            int not null default 45,
    min_dte            int not null default 7,
    notify_email       boolean not null default false,
    risk_profile       text not null default 'balanced',  -- conservative|balanced|aggressive
    structures_enabled text[] not null default '{bull_put,bear_call,iron_condor}',
    gate_overrides     jsonb not null default '{}'::jsonb, -- TOGGLEABLE tier only;
                                                           -- validated server-side
    regime_strictness  text not null default 'balanced',   -- relaxed|balanced|strict
    max_concurrent     int  not null default 5,
    prefs              jsonb not null default '{}'::jsonb,
    updated_at         timestamptz not null default now()
);
```

All three get owner-scoped RLS (`select/insert/update/delete using (auth.uid() =
user_id)`), reusing the `public.set_updated_at()` trigger from `0001`. This
mirrors `user_settings` (0003), which is browser-managed under RLS — so the
Simmer frontend can CRUD the watchlist **directly via Supabase**, no backend
round-trip needed for list management. The backend reads it service-role for the
watcher loop.

### DuckDB — appended to `db.py`'s `_SCHEMA`

Idempotent DDL in the existing house style (`CREATE TABLE IF NOT EXISTS`).

| Table | Purpose |
|---|---|
| `simmer_snapshots` | ts, symbol, expiration, spot, iv_rank, iv_pct, atm_iv, expected_move_1sd, expected_move_2sd, put_wall, call_wall, zero_gamma, skew_25d, term_slope, liquidity_score |
| `simmer_readiness` | ts, symbol, expiration, composite score + every component sub-score + gate results (JSON) + suggested structure/strikes/credit |
| `simmer_iv_history` | session_date, symbol, atm_iv — the rolling series IV Rank is computed from (see below) |
| `simmer_news` | ts, symbol, headline_hash, source, published_at, sentiment, confidence, url — dedup by `headline_hash` |
| `simmer_catalysts` | symbol, event_type, event_date, session (bmo/amc), confirmed, source |
| `simmer_research_cache` | **Tier-1 cache**, PK `symbol`. One row per ticker holding the expiry-independent research block + a `computed_at` per field group, so a different-expiry run reuses it. See [Computation reuse](#computation-reuse--the-two-tier-cache) |
| `simmer_outcomes` | Post-hoc: did the short strike hold through expiration? Feeds calibration. |

`simmer_readiness` is the **tier-2** table and is keyed `(symbol, expiration,
ts)` — a second expiry on the same ticker is a separate record by construction,
while `simmer_research_cache` is keyed on `symbol` alone so both share it.

**None of these DuckDB tables carry a user identifier.** They are market data.
All user-scoped state lives in Supabase under RLS.

**`simmer_iv_history` is the critical bootstrap dependency.** IV Rank is defined
against a trailing window (conventionally 52 weeks). On day one you have zero
history, so IV Rank is **undefined** — and a gate keyed on it would either pass
everything or block everything. Handling is specified in
[Gap analysis](#gap-analysis-and-open-risks).

## Backend API surface

All routes carry `dependencies=_GATE` (the `ensure_tool(user, "simmer")` gate),
follow the repo's no-prefix convention (full path in each decorator), and return
plain dicts.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/simmer/config` | Tickers allowed, knob defaults, engine version |
| `GET` | `/simmer/watchlist` | Current user's watchlist + latest readiness per row |
| `POST` | `/simmer/watchlist` | Add `{symbol, expiration?}` — validates the symbol has a tradable chain |
| `DELETE` | `/simmer/watchlist/{symbol}` | Remove |
| `PATCH` | `/simmer/watchlist/{symbol}` | Set expiration / active / position |
| `GET` | `/simmer/analyze/{symbol}` | Full on-demand cook: readiness + all components + suggestion |
| `GET` | `/simmer/expirations/{symbol}` | Selectable expirations with DTE + a recommended flag |
| `GET` | `/simmer/news/{symbol}` | Last-24h scored headlines + velocity + catalyst flags |
| `GET` | `/simmer/alerts` | Alert feed, paginated |
| `POST` | `/simmer/alerts/ack` | Acknowledge |
| `GET` | `/simmer/status` | Watcher-loop health (mirrors `/status`) |
| `POST` | `/simmer/sso/ticket` | Issue SSO hand-off ticket (see above) |
| `POST` | `/simmer/sso/redeem` | Redeem for a fresh session |

`/simmer/analyze/{symbol}` is the workhorse and must be **pure given its
inputs** — the same function the watcher loop calls, so the on-demand and
scheduled paths can never diverge. This mirrors how `engine.compute_engine_output`
serves both the poller and `/snapshot`.

## Snapshot render endpoint (simmer-snap)

The soljet-postiz snapshot service (`simmer-snap`, headless Chromium) screenshots
a Simmer card to attach to a social post. It **must not** screenshot the SPA at
`simmer.facades.trade` — that page is behind user login and a headless browser
has no session, so it only captures the sign-in dialog. Instead it hits a
dedicated, server-rendered endpoint on the backend:

| Method | Path | Auth | Returns |
|---|---|---|---|
| `GET` | `/simmer/snap/{SYM}` | **Bearer `SIMMER_API_TOKEN`** (machine, read-only) | Standalone HTML card (inline CSS) |

- **Source:** `app/simmer_snap.py::render_snap_card` renders the **cached readiness
  envelope** (same data the read-only API exposes) into a self-contained document
  — no SPA, no user JWT. The secret stays server-side.
- **Crop target:** a single `[data-snap="card"]` element (600px wide). Shows
  READY (full trade block: structure/strikes/credit/POP/EV) or the refusal card
  (NO TRADE + gate count) exactly as the dashboard would.
- **Bearer** is the same read-only `SIMMER_API_TOKEN` the integration API uses
  (Secret Manager `simmer-api-token`) — not a user session.

### What the postiz `simmer-snap` side must set (two changes, in that repo)

1. **Config/env** — point the snap URL template at
   `https://edge.facades.trade/simmer/snap/<SYM>` (was the SPA `?snap=1&symbol=`).
2. **Code** — a plain page-open won't carry the token, so set the header before
   navigating and crop the element:
   ```js
   await page.setExtraHTTPHeaders({ Authorization: `Bearer ${SIMMER_API_TOKEN}` });
   await page.goto(`https://edge.facades.trade/simmer/snap/${sym}`);
   await page.locator('[data-snap="card"]').screenshot({ path: out });
   ```
   The token is already available on that side (Secret Manager `simmer-api-token`).

> The SPA's `?snap=1` mode still exists but is **superseded** for the poster by
> this endpoint (login-free, secret server-side). Sibling read-only endpoints for
> the poster's data fetch: `GET /simmer/ready?since=` and
> `GET /simmer/state/{SYM}?block=…`, same bearer.

## User settings and overrides

Not every gate should be adjustable. The governing distinction is **safety gates
vs preference gates** — the first exist to prevent a loss the user won't see
coming, the second encode legitimate taste.

### Three tiers

**🔒 Locked — never user-adjustable**

| Gate | Why it cannot be optional |
|---|---|
| Catalyst lockout | Selling through an unpriced binary is the fastest way to lose more than the trade could earn |
| Liquidity floor | An un-exitable spread is not a position |
| Dollar-friction test | Below it the edge is arithmetically inside costs |
| Chain sanity | Defensive; a crossed/locked market produces nonsense |
| Macro-table validity | Must fail visible, not open |

These are correctness, not preference. Making them optional would also **poison
calibration**, because outcomes across users would no longer be comparable.

**🎚 Tunable within bounds** — exposed as bounded ranges, never free text:

`min_score` · `min_iv_percentile` · DTE window · **short-delta band (hard-clamped
to 0.15–0.40)** · max concurrent alerts · regime-gate strictness (three levels,
not a raw ratio) · alert hysteresis margin.

> The clamp matters. A user who sets short delta to 0.05 has silently opted into
> the measurably negative-EV region. Bounds are how the research reaches the user
> without a lecture.

**🔘 Freely toggleable**

Structures traded (bull put / bear call / iron condor) · notification channels ·
per-ticker overrides · and the **soft** signals: sentiment weighting, squeeze
veto, sector-dispersion check.

### Why this is nearly free

Per-user thresholds apply at **read/alert time, not compute time**. The engine
produces one readiness row per `(symbol, expiration)` regardless of who is
watching; each user's filter runs on read. **Twenty users with twenty different
configurations still cost one computation.** Settings do not multiply the sweep —
they are a view over shared state.

### The hard requirement: calibration is config-independent

**`simmer_outcomes` records the *engine's* verdict, never the user's filtered
view.** If outcomes were keyed to whatever thresholds happened to be set, the
table becomes a mush of configurations and can never answer "does this component
predict anything" — which is the entire point of the loop.

Useful consequence: because every alert already stores the full component
breakdown in `payload`, a user can be shown retroactively what they *would* have
seen at a looser threshold, with no recomputation.

### Schema

Extends `public.simmer_settings` (migration `0010`):

```sql
structures_enabled  text[]  not null default '{bull_put,bear_call,iron_condor}',
gate_overrides      jsonb   not null default '{}'::jsonb,  -- toggleable tier only
regime_strictness   text    not null default 'balanced',   -- relaxed|balanced|strict
max_concurrent      int     not null default 5,
```

Per-ticker overrides live on `simmer_watchlist` rather than here, so a user can
disable the squeeze veto for one name without loosening it globally.

**Server-side enforcement is authoritative.** `gate_overrides` is validated
against the toggleable allow-list on write; a client asking to disable a locked
gate is rejected, not silently ignored.

### UI shape

**Presets first** — Conservative / Balanced / Aggressive (`risk_profile`) — with
an **Advanced** drawer for individual knobs. Most users should never open it.

**Surface active overrides on the card, not buried in settings:**

> ⚠️ *Squeeze veto off — this name has 11 days-to-cover.*

A user who sees a suggestion they don't understand will lose trust in the engine
rather than in their own configuration. Say which guard is down, where they are
looking.

## Frontend

**Stack: SvelteKit (Svelte 5 runes) + TypeScript + Tailwind v4 +
`adapter-static` in SPA mode.**

Chosen over SolidJS on solo-dev velocity grounds rather than benchmarks: at a
5-second poll cadence the runtime difference is invisible, while SvelteKit's
maturity, first-party Vercel adapter, first-party Tailwind v4 guide, larger
ecosystem, and substantially larger AI training corpus all compound daily.
Svelte's failure mode under AI assistance is a compiler error; Solid's is a
component that silently renders once and never updates (destructured props).

Guard against the one real Svelte risk — models emitting Svelte 4 idioms — by
pinning `svelte@^5`, running `svelte-check` in CI, and adding to `CLAUDE.md`:

> Simmer is Svelte 5 runes only — `$props()`, `$state`, `$derived`, `$effect`,
> snippets. Never `export let`, `$:`, `<slot>`, or stores unless cross-module.

### Visual parity with Matrix

Matrix's design system lives in a hand-written `<style>` block
(`market/ui/index.html:21–120`), not in Tailwind utilities — `.card`, `.pill`,
`.badge-*`, `.liq-*`, `.composite-good/meh/bad`, `.neon`, `.toast`, `.gate-*`,
ground `#07090d`. Port that block verbatim into `src/app.css` under Tailwind v4's
`@theme` + `@layer components`. That gets ~95% parity by construction. Matrix
uses the Tailwind **v3** Play CDN and Simmer will be on **v4** (OKLCH ramps), so
spot-check `slate-*`/`emerald-*` shades side by side.

### Config injection — keep the runtime pattern

**Do not use `VITE_*` env vars for `api_base`.** They inline at build time, so the
backend URL would be frozen into the bundle and any change would need a full
rebuild. Instead, mirror `deploy.sh`: write `build/edgelane.config.js` **after**
`npm run build`, defining the same `window.__EDGELANE_*__` globals, plus
`__EDGELANE_MATRIX_ORIGIN__` for the SSO peer.

Serve that file with `Cache-Control: no-store` via `vercel.json` headers.

> **Superseded (2026-08):** this section originally justified the pattern by the
> rotating quick-tunnel URL and the `app_config.api_base` / Edge Config pointers.
> The backend now sits on the permanent hostname `edge.facades.trade`, both
> pointers are gone, and `EDGELANE_API_BASE` is simply baked. The separate config
> file is still the right shape — it keeps the URL and the public auth keys out of
> the compiled bundle — but there is no longer any runtime self-heal behind it.

### Component inventory

Reusable from Matrix (port CSS + logic near-verbatim): `AuthGate` (signup/signin
tabs, Turnstile, resend), `AppShell`/`Header`/`StatusPills`, `ProfileMenu`,
`SettingsPanel`, `Toast`, `Tooltip`, `Modal`, `ScoreBadge`/`LiquidityBadge`,
`fmt` helpers, `ExpiryPicker`.

Net-new: `TickerWatchlistManager`, `ReadinessCard`, `SentimentNewsPanel`,
`GexDexWallChart`, `IvRankGauge`, `ExpectedMoveViz`, `AlertFeed`, `ProductGate`
(the "not enabled for Simmer" screen).

Matrix has **no chart library** — every visual is text/DOM. All four
visualisation components are genuinely new; build them as inline SVG and load
the `dataviz` skill before starting them.

`ProductGate` is the one genuinely new gating concept: Matrix gates on session
presence alone, Simmer must additionally check `tools_enabled ∋ 'simmer'`.

## Deployment

New Vercel project **`edgelane-simmer`**, deployed from `simmer/ui/`, built with
`adapter-static` (pure static — no serverless cost).

### `deploy-simmer`

**Shipped.** `deploy.sh` grew `-s|--simmer` with `stage_simmer()` /
`deploy_simmer()` mirroring the Matrix pair, rather than a second script.
`stage_simmer()` runs `npm ci && npm run build` in `simmer/ui/`, then writes
`build/edgelane.config.js` from `deploy/.env` exactly as `stage_frontend()` does
— `EDGELANE_SIMMER_*` wins if set, otherwise the shared `EDGELANE_*` values, so
one `deploy/.env` drives both products.

Config-baking lives **only** there. No make target reads `deploy/.env` itself:

| Target | What it does |
|---|---|
| `make simmer-ui-dev` | Vite dev server, **unbaked** — `api.ts` falls through to `http://127.0.0.1:8789` (what `make run-dev` serves). Override with `?api=…`. |
| `make simmer-ui-build` | `deploy.sh --simmer-build` — full build **with** config baked from `deploy/.env`, no Vercel deploy. |
| `make deploy-simmer` | `deploy.sh -s` — the same build, then push to Vercel. |

A blank `EDGELANE_API_BASE` is a hard failure, not a warning: there is no runtime
discovery fallback any more, so an unbaked production build cannot reach the
backend at all.

#### Why the deploy uses `--prebuilt` (do not "simplify" this)

`deploy_simmer()` runs `vercel build` locally, overwrites the runtime config in
`.vercel/output/static/`, then uploads with `vercel deploy --prebuilt`. That looks
like a needless extra step next to Matrix's plain `vercel deploy`. It is not.

A plain `vercel deploy` **uploads source and rebuilds on Vercel's side**, because
`simmer/ui/vercel.json` sets `"framework": "sveltekit"`. That remote rebuild
regenerates the output from `static/` — discarding the `build/edgelane.config.js`
that `stage_simmer()` had just baked. The deployed app then has
`__EDGELANE_API_BASE__ = null`, `resolveApiBase()` falls back to the page's own
origin, and every `/auth/*` POST hits the Vercel static host and returns **HTTP
405**. It reads like a broken backend; the backend is fine.

This bit Simmer in production (2026-08-30, "405 at sign-in") and Matrix never hit
it only by luck: Matrix's `vercel.json` declares **no** framework, so Vercel has
nothing to build and ships `dist/` verbatim.

Three guards now exist, because any one of them alone can be defeated:

1. `--prebuilt` — Vercel uploads what we staged and never rebuilds it.
2. `stage_simmer()` deletes any `simmer/ui/static/edgelane.config.js` before
   building. That file is gitignored, so it survives `git pull` on a deploy host
   and SvelteKit copies it into the output — a stale local dev config with a null
   API base is exactly what shipped in the incident above.
3. `verify_simmer_config()` fetches the live `edgelane.config.js` after deploying
   and warns loudly if the API base is not the one just baked. The frontend also
   `console.error`s on a production build with no baked base (`api.ts`), so the
   next occurrence names itself instead of presenting as a 405.

### Four things that will break if missed

1. **CORS — already satisfied for both hostnames Simmer answers on.** The regex
   in `config.py` (and `edgelane_market.config.example`) is now:

   ```
   ^https://(edgelane-matrix|edgelane-simmer)\.vercel\.app$|^https://(matrix|simmer)\.facades\.trade$  (exact hosts — no wildcards)
   ```

   The first branch covers the raw Vercel origin `edgelane-simmer.vercel.app`;
   the second covers the public Facades subdomain `simmer.facades.trade`. **No
   config change is needed** for either.
   ⚠️ Both branches are load-bearing. A Vercel project renamed to something that
   does *not* start with `edgelane` (e.g. `simmer-edgelane.vercel.app`) fails the
   first branch, and a new product subdomain that isn't `matrix`/`simmer` fails
   the second — either way every API call from the browser silently dies on a
   preflight. **Do not rename the Vercel project or add a product subdomain**
   without also widening `CORS_ALLOW_ORIGIN_REGEX` in `edgelane_market.config`
   (and its `.example`). This is one of the three places the portal hostnames are
   hardcoded — the others are `_facades_allow_fragment()` in `deploy.sh` and
   `EDGELANE_API_BASE` in `deploy/.env`.
2. **Supabase redirect allow-list.** `sync_supabase_site_url()` rewrites
   `uri_allow_list` on every deploy from `$VERCEL_PROJECT`. Extend it to include
   the Simmer origin or confirmation/magic-link emails will redirect wrong.
3. **Turnstile allowed-domains.** Add `edgelane-simmer.vercel.app` to the widget
   config, or the teaser dies with error `110200` (hostname not allowed).
4. **Vercel project linking.** `.vercel/project.json` at the repo root is pinned
   to `edgelane-matrix`. Simmer needs its own project link — deploy with
   `VERCEL_PROJECT=edgelane-simmer` from the `simmer/ui/` directory, which keeps
   its own `.vercel/`.

Backend needs **no new deployment surface**: `/simmer/*` routes ship inside the
existing image via `make deploy-be-restart`, and reach the frontend over the same
named Cloudflare tunnel (`edge.facades.trade`) that Matrix and Torque use.

## Configuration

> **Current state, due to change.** This describes how Simmer is configured
> today. Torque has since moved all of its per-ticker data into the database;
> the plan to do the same for Simmer is in
> [Database-held ticker and engine setup](#database-held-ticker-and-engine-setup).

Follows the **Torque config precedent**: a Python module of defaults, optionally
deep-merged with a JSON override file — not a second KEY=VALUE file.

`market/backend/app/simmer_config.py`:

- Global engine knobs: component weights, gate thresholds, DTE window, sweep
  interval, news lookback, cache TTLs.
- Per-ticker overrides: min liquidity, wall-strength floor, whether the name is
  eligible at all (some tickers have chains too thin to sell).
- Accessors mirroring `torque_config.py`: `tickers()`, `ticker_rule(symbol)`,
  `weights()`, `gates()`.
- Overrides loaded from `simmer/simmer_tickers.json`, discovered via env
  `SIMMER_TICKERS_CONFIG` then by walking `Path(__file__).parents`, checking
  `simmer/simmer_tickers.json` and then a bare `simmer_tickers.json` beside each
  ancestor (so it resolves at `/srv/app` in the container, where `parents[3]`
  doesn't exist).

Secrets and environment-level settings (Gemini API key, any news-provider key)
belong in `edgelane_market.config` alongside the existing keys, surfaced through
`config.py`'s `Settings` model with the usual `_coerce` line per key. **Do not
put API keys in `simmer/simmer_tickers.json`** — that file is tracked in git and
not covered by the gitignore patterns.

## Database-held ticker and engine setup

**Status: built** (migration `0022_simmer_setup.sql`, refreshed by `simmer_config.setup_loop`). The design: Simmer works the way Torque
now does (see `docs/torque_spec.md` → *Per-ticker strike config*): every setting that
is data rather than algorithm lives in Supabase, every backend container reads
the same rows, an edit applies without a redeploy, and nothing per-ticker is
hardcoded in code or read from a JSON file.

### Why

- **Multiple containers.** A JSON file mounted into one container can't be the
  source of truth once the backend runs as several. The database is shared.
- **Edits without a redeploy.** Today a tuning change means editing
  `simmer/simmer_tickers.json` and running `make deploy-be-restart`.
- **One place.** Per-ticker data is split today between hardcoded dicts in
  `simmer_config.py`, the JSON file, and Torque's spot-symbol map (which
  `simmer_data_provider` borrows).

### What lives where today

| Setting | Today | After |
|---|---|---|
| Default universe (`TICKERS`: AAPL … TSLA) | code | `simmer_tickers_setup.default_watchlist` |
| Data-only symbols (`INDEX_DATA_SYMBOLS`: SPY, QQQ, VIX) | code | `simmer_tickers_setup.index_data` |
| Blocked from trading (`BLOCKED_TICKERS`: SPX, NDX, RUT, DJX, VIX) | code | `simmer_tickers_setup.blocked` |
| Per-ticker rule (`_BASE_RULE` ⊕ `_TICKER_OVERRIDES`: eligible, tick, min OI, wall floor, structures, is_index, squeeze veto; NVDA/TSLA min OI 1000) | code | one row per ticker in `simmer_tickers_setup` |
| Commission (`COMMISSION_PER_CONTRACT`) | code (empty → 0.35) | `simmer_tickers_setup.commission_per_contract` |
| Spot-quote symbol (Torque's map + `_YAHOO_EXTRA_SYMBOLS` for VIX/VIX3M) | code | `simmer_tickers_setup.yahoo_symbol` |
| Engine sections (weights, gates, targets, decision bands, earnings, management, vol, DTE tiers, catalyst, cadence, TTLs, velocity, news, sentiment, squeeze, regime, user clamps, social) | code defaults ⊕ `simmer_tickers.json` (today: `gates` with `dte_min: 0`, and `social`) | code defaults ⊕ `simmer_engine_settings` |
| Engine version (`ENGINE_VERSION`) | code ⊕ JSON | `simmer_engine_settings` (`engine` section) |
| Locked vs toggleable gates (`LOCKED_GATES`, `TOGGLEABLE_GATES`) | code | **stays in code** — a safety contract, not tuning |
| Per-user watchlist (`simmer_watchlist`) and user settings (`simmer_settings`) | Supabase | unchanged |

### Table 1 — `public.simmer_tickers_setup`

One row per symbol Simmer knows about. Columns:

| Column | Meaning |
|---|---|
| `ticker` text PK (uppercase) | the symbol |
| `enabled` bool | false = treated as unknown (settings kept for history) |
| `sort_order` int | display / default order |
| `default_watchlist` bool | in the default universe (today's `TICKERS`; also the dev fallback when the watchlist can't be read) |
| `index_data` bool | quoted every sweep for the regime gate, never traded (SPY, QQQ, VIX) |
| `blocked` bool | can't be traded or added to a watchlist (SPX, NDX, RUT, DJX, VIX) |
| `eligible` bool | false = chain too thin to sell; skipped without running the liquidity gate |
| `tick`, `tick_above_3` | price step; `tick_above_3` applies at prices ≥ $3 (penny pilot), null = `tick` everywhere — same rule as Torque |
| `min_open_interest` int | liquidity floor (null = the `gates` default) |
| `wall_strength_floor` text | `low` / `medium` / `high` |
| `structures` text[] | allowed structures (`bull_put`, `bear_call`, `iron_condor`) |
| `is_index` bool | uses the index sentiment half-life |
| `squeeze_veto` bool | call-side squeeze guard on/off |
| `sector` text | for the sector-dislocation check (`ticker_rule(sym)["sector"]`, unset today → "unknown") |
| `commission_per_contract`, `extra_fee_per_contract` numeric | per contract per leg, one way (null = 0.35 / 0) |
| `yahoo_symbol` text | spot-quote symbol (`^VIX`, `^VIX3M`, …; null = the bare ticker) |
| `daily_min_range`, `daily_max_range` numeric | reserved for later, as on Torque's table |
| `notes`, `created_at`, `updated_at` | |

Seeded from today's code values exactly: the 13 default names, SPY/QQQ/VIX as
`index_data`, SPX/NDX/RUT/DJX/VIX as `blocked`, SPY/QQQ `is_index` and not
`eligible`, NVDA/TSLA `min_open_interest` 1000, VIX/VIX3M Yahoo symbols.

### Table 2 — `public.simmer_engine_settings`

One row per section: `section` text PK (`weights`, `gates`, `targets`,
`decision`, `earnings`, `management`, `vol`, `dte_tiers`, `catalyst`, `cadence`,
`ttl`, `velocity`, `news`, `sentiment`, `squeeze`, `regime`, `user_clamps`,
`social`, `engine`), `settings` jsonb, `notes`, `updated_at`.

Each section is **deep-merged over the code defaults**, exactly as the JSON file
is today, so the code keeps the engine's built-in defaults (they are part of the
algorithm) and the table holds only what is tuned. Seeded with what
`simmer_tickers.json` overrides now: `gates` (including `dte_min: 0`) and
`social`. The `engine` section holds `engine_version`.

### How it's read — same pattern as Torque

- `simmer_config` keeps an **in-memory copy** of both tables, loaded in
  `main.py` before `simmer_loop` starts, and refreshed every
  `SIMMER_SETUP_REFRESH_SEC` (default 60). The existing synchronous accessors
  (`tickers()`, `ticker_rule()`, `index_data_symbols()`, `blocked_tickers()`,
  `commission_per_contract()`, `weights()`, `gates()`, … `resolved()`) read that
  copy, so `simmer_engine` stays a pure function of (inputs, cfg) and no caller
  changes.
- **A failed refresh keeps the last good copy.**
- **Fails closed until first loaded:** the watcher skips its sweep (nothing is
  scored or alerted) rather than falling back to the code defaults — those
  differ from production today (`dte_min` 7 in code vs 0 in use), so a silent
  fallback would change verdicts. `GET /simmer/config` reports whether the
  setup has loaded.
- The Simmer-only spot symbols move out of `simmer_data_provider` into
  `simmer_tickers_setup.yahoo_symbol`; it stops borrowing Torque's map.

### Calibration stays honest

An engine-settings edit changes verdicts, so it must stay visible to the
calibration loop ([The hard requirement: calibration is config-independent](#the-hard-requirement-calibration-is-config-independent)):

- every alert payload and `simmer_outcomes` row records a **settings
  fingerprint** (a hash of the resolved engine settings) alongside
  `engine_version`;
- a change to `weights`, `gates`, `targets` or `decision` must come with an
  `engine_version` bump in the `engine` row; the backend logs a warning if the
  fingerprint changes while the version doesn't.

### Removed once built

- `simmer/simmer_tickers.json`, its mount and `SIMMER_TICKERS_CONFIG` in
  `deploy/docker-compose.yml`;
- `_load_overrides_file` and the hardcoded per-ticker dicts in `simmer_config.py`
  (`TICKERS`, `INDEX_DATA_SYMBOLS`, `BLOCKED_TICKERS`, `_TICKER_OVERRIDES`,
  `COMMISSION_PER_CONTRACT`) and `_YAHOO_EXTRA_SYMBOLS`.

### Setup, tests, rollout

- **Migration:** the next free number under `supabase/migrations/`, creating both
  tables (RLS on, no policies — service role only, like `torque_tickers_setup`)
  and seeding them from a JSON block between `$seed$` markers with
  `on conflict do nothing`, so re-running never overwrites an edited row.
  Applied by **`make db-setup`**.
- **Tests:** like Torque's `tests/conftest.py`, load the seed straight from the
  migration file so tests and database can't drift. Cover: tables are the only
  source; failed refresh keeps the last copy; never-loaded = sweep skipped;
  section deep-merge over code defaults; locked gates can't be loosened from the
  table; the fingerprint and version-bump warning; seeded values equal today's
  resolved config (`resolved()` before == after, per ticker).
- **Rollout:** run `make db-setup` before deploying the code; remove the JSON
  file and its mount in the same deploy.

## Events to Postiz — the event ledger


**Scope: the event persist + posting ARCHITECTURE only.** Simmer keeps every one
of its own posting rules exactly as they are — which states post
(`watch_entered`, `ready`), the readiness bands, the earnings/off-hours-catalyst
allowance, the poster's min-gaps and `POST_ON_STATES`, email fan-out. Nothing
here changes *what* Simmer decides to post; it changes *how an event travels*
from the engine to the poster.

Matrix made this exact move on 2026-09-29 and it is live — see
`docs/matrix_spec.md` Part IV › "The ledger — engine records, poster reads".
This doc is the Simmer version of that change, adjusted for the one thing
Simmer has that Matrix doesn't (an exactly-once publish guarantee, §3).

Ownership: **simmer-development** owns every file named below, in both repos.

---

### 1. Why

Today a Simmer event is a Pub/Sub message with attributes only. To build the
post, the GCP side calls **back** into EdgeLane over the tunnel:

| step | today |
|---|---|
| numbers + wording | `simmer-poster` → `GET /simmer/state/<SYM>?block=card\|score\|gates\|sentiment\|evolution` |
| image | `simmer-snap` → loads `GET /simmer/snap/<SYM>` in Chromium and screenshots it |
| dedupe | EdgeLane DuckDB `simmer_published_events` (exactly-once topic publish) |

Two problems:

1. **Stale posts.** Both calls render from the readiness cache *at fetch time*,
   not at event time. A post can describe a later state than the transition
   that triggered it.
2. **Coupling.** The engine has to serve the poster over the tunnel on every
   post; the poster can't work without EdgeLane being reachable at that moment.

### 2. Target flow

```
engine detects a postable transition
  └─ freezes: attributes + state blocks + card HTML   (at THIS moment)
  └─ INSERT into Supabase simmer_event_ledger          (unique event_id)
       └─ only if it was a NEW row → publish Pub/Sub   (attributes + ledger=1, event_at)
                                          │
simmer-poster (Cloud Run, push) ◄─────────┘
  └─ claim row (atomic) → compose from row.data
  └─ simmer-snap renders row.snap_html  (set_content, network blocked)
  └─ post → mark row done → prune rows older than 1 day
```

The engine **only detects and records**. It no longer serves the poster.
Nothing in the normal path calls `/simmer/state` or `/simmer/snap`.

### 3. The one Simmer-specific difference: exactly-once publish

`simmer_published_events` exists so a transition re-seen across sweeps (or
watched by many users) is published to the topic **once** per
`(symbol, expiry, state, UTC day)`. The ledger must keep that guarantee — the
`event_id` (`SMR-<SYM>-<YYMMDD>-<expiryYYMMDD>-<state>`) is already the key.

Two consequences for the design, both different from Matrix:

- **Publish only on a NEW row.** Insert with
  `Prefer: return=representation,resolution=ignore-duplicates` and
  `on_conflict=event_id`. PostgREST returns `[row]` when it inserted and `[]`
  when the id already existed. Publish on `[row]` only. (Matrix's helper,
  `supabase_admin.insert_row_ignore_duplicates`, returns `True` for both —
  Matrix re-publishes on purpose and dedupes downstream. Simmer needs the
  distinction, so use or add a variant that reports it.)
- **"Done" keeps a tombstone, not nothing.** If the poster *deleted* the row
  after posting, a same-day re-seen transition would insert a fresh row and
  publish again — losing exactly-once. So `done` **clears the payload**
  (`data`, `snap_html`, `attributes` → empty) and sets `status = 'posted'`,
  keeping the `event_id` row as the dedupe key. `prune` then removes rows older
  than **1 day**, which outlives the UTC-day scope of the id.

  This still honours "get rid of the data after posting": the posted row
  carries no payload, only the key that stops a duplicate.

### 4. Schema — `public.simmer_event_ledger` (new migration)

Own table, own functions, own token — **not** Matrix's. Same separation as the
topics (`facades.ticker-events` vs `facades.matrix-events`).

Use the next free migration number. **Check `ls supabase/migrations/` first:**
parallel sessions have collided on numbers before (Matrix's ledger was
renumbered to 0017/0018 after Torque took 0014–0016).

| column | type | notes |
|---|---|---|
| `id` | uuid pk | `gen_random_uuid()` |
| `event_id` | text **unique** | `SMR-…` — the exactly-once key |
| `product` | text | `'simmer'` |
| `symbol`, `state`, `expiry` | text | `state` ∈ `watch_entered`, `ready` |
| `event_at` | timestamptz | when the ENGINE detected it |
| `attributes` | jsonb | every Pub/Sub attribute, incl. `off_hours_catalyst` |
| `data` | jsonb | the `card` / `score` / `gates` / `sentiment` / `evolution` blocks, frozen |
| `snap_html` | text | the card, standalone HTML, frozen |
| `status` | text | `pending` → `claimed` → `posted` |
| `claimed_at`, `claimed_by`, `posted_at` | | |
| `created_at` | timestamptz | `now()` |

RLS **on, no policies** — browser and signed-in users can't read it. The
backend writes with `service_role`.

`SECURITY DEFINER` functions, each gated by a ledger token (store only its
sha256, in a single-row table with RLS and no policies), `grant execute` to
`anon, authenticated`, helper not callable:

| function | does |
|---|---|
| `simmer_ledger_peek(token, event_id)` | read, don't consume — for dry-runs |
| `simmer_ledger_claim(token, event_id, worker)` | atomic `pending → claimed`, returns the row; a claim older than 15 min is re-claimable |
| `simmer_ledger_done(token, event_id)` | clear payload, `status = 'posted'` (the §3 tombstone) |
| `simmer_ledger_prune(token, before)` | delete rows with `event_at < before`, never a claim held in the last 15 min |

Copy `supabase/migrations/0017_matrix_event_ledger.sql` + `0018_matrix_ledger_peek.sql`
as the template; change the table/function names, the `done` semantics (§3),
and add `posted_at`.

**Why not the service key on the poster:** it can decrypt users' broker tokens
(`get_broker_secret`). The poster gets a ledger-only token that can touch this
one table and nothing else. Secret Manager name: `simmer-ledger-token`.

### 5. EdgeLane changes (engine)

At both publish call sites in `app/simmer_watcher.py` (the in-hours transition
loop, ~L1424, and the off-hours-catalyst path, ~L1488) — the readiness envelope
`env` is already in hand there, which is exactly what needs freezing:

1. **Freeze synchronously**: deep-copy `env` before anything else can mutate it.
2. **Build the row** off the event loop (`asyncio.to_thread`):
   - `data` = each block from `routes/simmer.py::_state_block(env, block, db)`
     (`evolution` reads readiness history — freeze that too).
   - `snap_html` = `simmer_snap.render_snap_card(env, ready=…, watch=…)`, the
     same function `/simmer/snap` serves today.
   - `attributes` = the existing publish attributes, plus the `takeaways`.
3. **Insert**; publish **only if the row is new** (§3), adding `ledger=1` and
   `event_at` to the attributes. No row → no message.
4. Stays best-effort and never raises, like today — and must not block the
   sweep (Matrix learned this: a slow Supabase/Pub/Sub call inline on the poll
   path stretches the whole cycle; hand it to a background task).

Suggested home: a small `app/simmer_ledger.py`, mirroring `app/matrix_ledger.py`.

### 6. soljet-postiz changes (poster + snap)

Mirror what Matrix did (`src/lib/sources/matrix_ledger.py`,
`bin/matrix_poster.py`, `ops/matrix/snap/main.py`):

- **Ledger client** — `peek` / `claim` / `done` / `prune` over the four RPCs.
  Env: `SUPABASE_URL`, `SUPABASE_ANON_KEY` (public/publishable — the token is
  what authorizes), `SIMMER_LEDGER_TOKEN` (secret).
- **Poster** — on an event with `ledger=1`: `claim` (or `peek` when dry-run —
  a claim would block the real run), build the card from `row.data` (the
  blocks are the exact shapes `/simmer/state` returned, so the existing
  `simmer_source` card mapping can be reused), `done` after a successful post,
  and `prune` rows older than **1 day** on every run. Events without `ledger=1`
  (published before the cutover) may keep using the legacy callback path.
- **Snap** — accept `{"html": …}` and render it with `page.set_content()`,
  aborting every network request (the card is self-contained). Keep the
  URL path for legacy.
- **Deploy** — add the two env vars and `SIMMER_LEDGER_TOKEN=simmer-ledger-token:latest`;
  grant `facades-poster-sa` `secretAccessor` on `simmer-ledger-token`.

The poster's **existing Simmer rules stay untouched** — `POST_ON_STATES`,
min-gaps, the Firestore dedupe, the `off_hours_catalyst` honouring (read it from
`row.attributes`).

### 7. Past-tense wording

The ledger makes an event's age explicit (`event_at`). When the poster composes
a post about an event that is no longer "now" — a delayed or redelivered
message — the wording must say so ("entered watch" / "was ready" rather than
"is ready"), and live advice should be dropped. Matrix uses a 10-minute
threshold; pick what suits Simmer's cadence.

### 8. Retiring the DuckDB table

After the ledger is live and verified (§9), in EdgeLane:

- Remove `simmer_published_events` usage: `db.insert_simmer_published_event`,
  `db.simmer_published_event_exists`, the calls in `simmer_events.py`, and the
  dedupe check in `tools/simmer_fire_event.py` (point it at the ledger).
- Drop the table: add `DROP TABLE IF EXISTS simmer_published_events;` to the
  DuckDB schema in `app/db.py` (it runs on every boot, so it's idempotent), and
  remove its `CREATE`.
- Move `publish_transition`'s `db=`/`force=` dedupe parameters onto the ledger
  (`force` = skip the new-row check, for the admin fire tool).

Do this **after** cutover, not with it, so there is a rollback path.

### 9. Testing — lessons from the Matrix build

- **Isolate tests from real services.** `get_settings()` reads the real
  `edgelane_market.config`, which has events enabled and the Supabase service
  key. During the Matrix build the test suite wrote 14 fixture rows into the
  **live** ledger before anyone noticed. Add a `conftest.py` that starts from
  default `Settings()` and stubs the lowest real layers (the Pub/Sub client and
  the Supabase HTTP write) to **fail the test** if reached — see
  `market/backend/tests/matrix/conftest.py`.
- **End-to-end without posting.** Test the *deployed* poster on a Cloud Run
  revision with `--no-traffic --tag=…`, `SIMMER_POSTER_DRY_RUN=true`, and (if it
  has a market gate) the market gate off via an env override — then POST a
  Pub/Sub push envelope to the tag URL with an identity token.
- **⚠ Cloud Run traffic pinning.** Creating that `--no-traffic` revision pins
  traffic, and afterwards "latest ready" can point at the **dry-run** revision.
  Do NOT `--to-latest` blindly: route traffic explicitly to the clean revision
  first, confirm its env (no dry-run), *then* switch back to follow-latest.
  Matrix nearly shipped a silently-dry-run poster this way.
- **Prove the decoupling.** During the test, point the poster's legacy API base
  at an unreachable host and confirm EdgeLane's access log shows zero
  `/simmer/state` or `/simmer/snap` requests.

### 10. Checklist

- [ ] migration: `simmer_event_ledger` + 4 functions + token table (next free number)
- [ ] apply it; create `simmer-ledger-token` in Secret Manager; store its sha256
- [ ] engine: freeze → row → insert → publish-if-new, at both call sites
- [ ] tests: isolation conftest; freeze/new-row-only/no-row-no-message cases
- [ ] poster: ledger client, claim/peek, compose from row, done (tombstone), 1-day prune
- [ ] snap: accept `html`
- [ ] deploy: env + secret + IAM; no-traffic dry-run test; restore traffic safely
- [ ] verify: real row → deployed poster dry-run from ledger → zero callbacks
- [ ] **then** retire `simmer_published_events` (§8)

## Events to Postiz — the off-hours catalyst exception


> **Status (shipped 2026-09-15):** the EdgeLane side is built —
> `simmer_watcher.process_off_hours_catalyst_events` publishes a ready/watch
> event with `off_hours_catalyst="true"` when the market is closed and the name
> has a live catalyst (`_off_hours_catalyst`, read from the engine's earnings
> block). No email/alert-state, no event-band mutation; the closed-hours freeze
> is untouched. See §"What this repo would need" for the design.

**Written for the Postiz integration, not a change request against Simmer's
own product** — same posture as `docs/matrix_spec.md` Part IV (Postiz events). Nothing here
needs to ship immediately; it documents the flag Postiz's poster now honors,
so whenever this is built the two sides agree on the contract.

### What changed on the Postiz side

`bin/simmer_poster.py` now gates every event on US market hours (9:30–16:00
America/New_York, Mon–Fri, via `src/lib/market_hours.py` — the same window
`poller.py::_is_market_open()` already computes here, no holiday calendar
either side). A `ready`/`watch_entered` event that arrives while the market
is closed is **skipped by default** — a credit-spread call read against a
stale chain isn't something to publish as current.

**The one exception**: if the Pub/Sub message carries the attribute
`off_hours_catalyst=true`, the poster still posts — but
`compose_simmer()` appends a fixed disclaimer line:

> Alert generated while markets were closed, based on a catalyst and the
> last available options chain — check back at the next market open.

The poster **never decides this itself** — it has no news feed to judge "is
this a real catalyst" from. It only ever honors a flag EdgeLane's own engine
sets. No flag on an off-hours event → silently skipped, same as it would be
with no exception at all. This is intentionally identical in spirit to how
`docs/matrix_spec.md` Part IV §3 describes `win_rate_notable`: the engine is the
only thing that can make this call.

### What this repo would need, if built

Nothing here is required — Simmer already works within market hours with no
changes. This is only relevant if a real off-hours catalyst alert is wanted.

1. **The judgment call**: the existing catalyst-detection pipeline
   (this doc › "Catalyst detection — the hard gate", SEC EDGAR +
   news) currently only **vetoes** a `ready` call. Firing an off-hours alert
   would be the same detector used the other direction: a catalyst strong
   enough to matter, checked against the **last available options chain**
   (the most recent snapshot before close — not live, and the poller already
   knows this: `poller.py::poll_loop`'s `market_open`/`state.market_reason`
   are exactly this signal).
2. **The publish-side change**: in `app/simmer_events.py`'s
   `publish_transition(...)` (or wherever the `ready`/`watch_entered` event
   gets built), when `not _is_market_open(...)` and the catalyst check above
   passes, add one more Pub/Sub attribute:
   ```
   off_hours_catalyst   "true"
   ```
   Omit it (or set anything else) for a routine off-hours event — the
   default is silence, not a post.

The overnight-movers pipeline (Path B) shares this posture but is an import +
analysis feature, not a posting one — see `docs/simmer_path_b_spec.md`. An off-hours
*post* for an RQ name would use the same `off_hours_catalyst="true"` attribute.

### Summary

Net new here, if ever built: one attribute on the existing publisher, gated
by the existing catalyst detector against the last chain read. Postiz's side
is already live and waiting for it — no coordination needed beyond setting
that one attribute correctly.

## Testing

Mirrors the existing layout: `market/backend/tests/simmer/`, `asyncio_mode =
"auto"`, package with `__init__.py`.

| Suite | What it covers |
|---|---|
| `test_engine.py` | Scoring math against hand-computed fixtures — IV rank, expected move, POP, skew, composite. Pure functions, no I/O. |
| `test_gates.py` | Every hard gate: catalyst lockout, IV floor, liquidity floor, DTE window. Each must veto in isolation. |
| `test_auth_gate.py` | The 7-case pattern from `tests/torque/test_auth_gate.py`: anon 401, admin token 200, plain JWT 403, entitled JWT 200, auth-disabled no-op. |
| `test_watcher.py` | Loop resilience — one bad symbol doesn't kill the sweep; cancellation propagates; union-of-watchlists dedup. |
| `test_alerts.py` | Hysteresis: a score oscillating around the threshold fires exactly once. |
| `test_news.py` | Headline dedup by hash; sentiment client with a mocked Gemini response; malformed-response handling. |
| `test_sso.py` | Ticket single-use, TTL expiry, target allow-list rejection, uid binding. |

Simmer has **no JSX counterpart**, so there are no parity tests — the Python
engine is ground truth. That makes `test_engine.py` fixtures the only guard
against silent math regressions; they should be checked in as explicit
input→expected tables, not generated.

Outcome evaluation (did the short strike hold?) reuses the `evaluator.py`
pattern and writes `simmer_outcomes`, giving the same accuracy-calibration
capability Matrix has.

---

# Part III — Path A v1: the premium-selling readiness engine

## Scope and non-goals

### In scope

- Per-user watchlist of equity/ETF tickers, persisted server-side.
- Continuous (5-minute) evaluation of each watched ticker.
- A **composite readiness score** per ticker per expiration, built from
  volatility richness, structural walls, expected move, news sentiment,
  catalyst proximity, and liquidity.
- **Hard gates** that veto a name outright regardless of score (unpriced binary
  catalyst, IV too low, chain too illiquid).
- A concrete **suggested credit spread**: structure, short strike, long strike,
  width, credit, max loss, POP, and the reasoning behind each.
- **Alerting** when a watched name crosses into "ready".
- Single-expiration selection: auto-picked by default, user-overridable, **one
  expiry at a time** per ticker.

### Explicitly out of scope (v1)

- **Order placement.** Simmer recommends; Torque places. A "Send to Torque"
  hand-off is the integration point, not an embedded order ticket.
- **Directional trading.** Simmer only sells premium. It never suggests debit
  structures or naked directional plays.
- **Backtesting UI.** The outcome-evaluation loop records results (see
  [Testing](#testing)), but a backtest explorer is a later product.
- **Index products entirely** (SPX/NDX/SPY/QQQ/IWM, 0DTE or otherwise). That is
  Matrix's domain. Simmer targets multi-day **single-name** equity premium
  capture. **Decided 2026-08-15** — see the note below, because this decision has
  a real cost that the design must compensate for.
- **Portfolio/position management.** No position sizing across a book, no
  correlation limits, no margin modelling in v1.

### The honest limitation

Simmer's directional inputs (news sentiment, order-flow proxies) are **weak
signals over a 1–5 day horizon**. Its structural inputs (IV rank, expected move,
GEX walls, liquidity) are **strong**. The engine is therefore weighted so that
structure decides *whether* to sell and *where*, while sentiment only decides
*which side* to lean and can **veto** but never **promote**. This is stated up
front because it is the single most important design decision in the product,
and it is what keeps Simmer from becoming a sentiment toy.

### The cost of excluding indexes, and how the design compensates

Excluding index products is a deliberate product boundary, but it forfeits the
one variance risk premium the literature actually supports. Driessen, Maenhout &
Vilkov find a significantly negative VRP for the S&P 100 while **individual-stock
variance risk premia are "often zero or even positive"** — the index premium is a
*correlation* risk premium, and correlation risk does not exist in a single name.

So Simmer is **not harvesting a market-wide premium.** It cannot be, by
construction. What it does instead:

1. **Cross-sectional selection, not average capture.** Ranking `IV30 / RV20`
   *within the user's watchlist* does not require a positive average premium to
   exist — only that some names are richer than others *today*. A far weaker and
   more defensible claim.
2. **Refusal as the primary output.** If the average single name offers no edge,
   the value is in rejecting the ~85–90% that clearly don't and surfacing only
   the rich tail.
3. **Left-tail removal via the catalyst veto.** In a negative-skew carry
   strategy, removing blowups is worth more than collecting extra premium. This
   is the most plausible source of real edge in the product.

**Consequence for validation:** the cross-sectional VRP percentile must be shown
to discriminate out-of-sample *net of costs* before this product can claim to
work. That is why outcome recording moves to Phase 2 — see the build plan.

## The readiness engine

### Architecture: gates, then rank

Every surveyed platform that publishes anything uses **hard structural gates
followed by a soft ranking layer** — not one big weighted sum. Simmer follows
that, and it also matches EdgeLane's existing engine shape.

```
chain + news + catalysts
        │
        ▼
  ┌───────────┐   any gate trips → VETOED, score suppressed,
  │ HARD GATES│   reason surfaced. No amount of score overrides.
  └─────┬─────┘
        │ all clear
        ▼
  ┌───────────┐
  │ STRUCTURE │   which side(s) are sellable — bull put / bear call / IC
  └─────┬─────┘
        ▼
  ┌───────────┐
  │  STRIKES  │   short strike outside BOTH expected move AND wall
  └─────┬─────┘
        ▼
  ┌───────────┐
  │ COMPOSITE │   0–100 readiness, weighted components
  └───────────┘
```

### Hard gates (veto — no score overrides these)

| Gate | Rule | Rationale |
|---|---|---|
| **Catalyst lockout** | Any confirmed binary event (earnings, hard-block 8-K item, macro release) inside the tenor → veto. Unconfirmed earnings → block the whole week. | Selling premium through an unpriced binary is the fastest way to lose more than the trade could earn |
| **Liquidity floor** | Quoted spread width ≤ **8% of credit** (≈ ≤3% of spread width); OI ≥ several hundred per leg; non-zero size at the touch | Derived, not folklore — see below |
| **DTE window** | Configurable, default 7–45 DTE, **plus** a friction test: expected gross EV in **dollars** ≥ 2 × round-trip cost | DTE alone is the wrong gate — see the 0DTE table |
| **Volatility floor** | **IVP < 40** (or IVR < 25) → veto | Below IVR ~20, forward IV/RV < 1.0 — negative EV before costs |
| **VRP floor** | **IV / RV_YangZhang < 1.15** → veto | A *ratio*, never vol points |
| **Short delta band** | Outside **0.20–0.35** → veto | 5–10Δ shorts are measurably negative-EV |
| **Chain sanity** | Spot within chain range; both legs quoted; no crossed/locked markets; greeks present | Defensive |
| **Macro table validity** | Refuse to score any expiry beyond `macro_calendar.json`'s `valid_through` | Fails visibly instead of silently selling through a CPI print |

> **A high-IVR *filter* is deliberately NOT a gate** — only a low-IVR *floor* is.
> See the empirical finding below.

#### Why the liquidity gate is 8% of credit

Gross EV is ~7% of max risk at 20% relative VRP. Round-trip friction is
approximately the full quoted bid-ask. For a 5-wide spread at ~$3.75 max risk:

| bid-ask width | round-trip cost | net EV |
|---|---|---|
| $0.02 | 0.53% of risk | +6.87% |
| $0.05 | 1.33% | +6.07% |
| $0.10 | 2.66% | +4.74% |
| $0.20 | 5.32% | +2.08% |
| **$0.40** | **10.64%** | **−3.24%** |

**Friction eats the entire edge somewhere between $0.20 and $0.40 of width.** The
gate is derived from that, not chosen by convention.

#### Why DTE alone is the wrong gate

Frictions are fixed in dollars while the dollar edge shrinks with DTE. At 12Δ
short, width 0.4% of spot, $0.10 round-trip, 1 DTE:

| underlying | spot | friction (% risk) | net EV |
|---|---|---|---|
| $50 stock | 50 | 55.7% | **−48.7%** |
| $100 stock | 100 | 27.8% | **−20.8%** |
| $500 ETF | 500 | 5.5% | +1.5% |
| SPX | 5,000 | 0.54% | **+6.5%** |

**0DTE credit spreads cannot clear frictions on a $50–100 single name.** They work
on SPX/NDX because dollar widths are large relative to fixed costs — which is why
0DTE volume concentrates there. Since Simmer targets single names, short-DTE
candidates must pass the dollar-friction test, not merely a DTE bound.

### Volatility richness — and the finding that shaped it

**IV Rank** (ORATS' published formula, and the industry-standard one):

```
IV Rank = (IV_now − IV_min_52w) / (IV_max_52w − IV_min_52w) × 100
IV Percentile = % of trading days in the past year with IV < IV_now
```

⚠️ **Terminology trap:** Market Chameleon's "IV30 % Rank" is actually a
*percentile* despite the name. Ours follows the ORATS/tastytrade convention
above. Label both explicitly in the UI and the API to avoid ambiguity.

**The empirical result that matters:** Option Alpha's own published backtest (DIA
put credit spreads, ~50 DTE, 40-delta short, 50% profit target) found that
filtering to **IVR ≥ 50 collected 28% more premium per trade — and lost 71%
overall**, versus −4% with no IV filter, with a 93% early drawdown. High IV pays
more per trade because it is *correctly* pricing more risk.

A third-party study (595 symbols) found the **dual** filter IVR > 50 **AND**
IV Percentile > 50 lifted short-iron-condor win rate to **56.8% from 48.2%**.

Conclusion, and it is a real departure from the requirements doc's "only sell
when IVR is above 40–50%": **a high-IVR *filter* is not justified, but a low-IVR
*floor* is.** Bucketing by IVR against the subsequent 45-day IV/RV ratio:

| IVR bucket | forward IV/RV | % with IV > RV |
|---|---|---|
| **0–20** | **0.95** | 39.6% |
| 20–40 | 1.10 | 67.1% |
| 40–60 | 1.20 | 77.7% |
| 60–80 | 1.28 | 76.4% |
| 80–100 | 1.37 | 89.9% |

**Below IVR ~20 the forward IV/RV is under 1.0 — selling premium there is
negative-EV before costs.** That justifies a floor gate. Above it, treat the
level as a soft weight: a rich-IV name with broken structure should still score
badly, and a moderate-IV name with excellent structure should still be sellable.

#### Gate on percentile, display rank

IVR is a **two-point statistic** — a single vol spike pins the denominator for a
full year, and its mean drifts *down* as the lookback grows because the max only
ratchets up. IVP is an order statistic over all N points and self-centres near 50
at any lookback. This is the documented post-COVID SPY pathology, where IVR read
below 20 for months while IV sat well above its pre-COVID median.

**Compute both; gate on IVP; display IVR** (users recognise it).

Two implementation details that will silently corrupt the series:

- **Use ex-earnings IV for the history.** Otherwise every quarterly earnings
  cycle injects a spurious spike that pins the 52-week max for a year.
- **Interpolate in total variance, not in IV.** Near IV 0.350 @ 23d and far
  0.280 @ 37d gives 0.3150 IV-linear vs 0.3087 variance-linear — a 0.63 vol-point
  bias applied daily. Cboe's own VIX methodology interpolates variance.

#### The realized-vol estimator can invert the engine

Simulated with realistic overnight gaps (35% of variance overnight), true
vol = 0.300:

| estimator | measured | verdict |
|---|---|---|
| Close-to-close | 0.296 | unbiased, noisy |
| Parkinson | 0.234 | **~23% biased LOW** |
| Garman-Klass | 0.231 | **~23% biased LOW** |
| **Yang-Zhang** | **0.292** | unbiased **and** ~5× more efficient |

Parkinson and Garman-Klass only see the intraday range, so they miss overnight
gaps entirely. On a genuinely marginal name at true IV/RV = 1.10, they report
1.41–1.43 and **sail through a "IV/RV > 1.20" gate** — a universal false
positive. **Use Yang-Zhang.** This single choice determines whether the VRP gate
works at all.

#### Cold start — this solves the IV-history bootstrap problem

A **cross-sectional VRP percentile** — rank `IV30 / RV20` across the watchlist
*today* — needs **zero history** and performs on par with 252-day IVR:

| quintile | time-series IVR | cross-sectional VRP pct | 50/50 blend |
|---|---|---|---|
| Q1 | 0.918 | 0.926 | 0.906 |
| Q5 | 1.310 | 1.323 | 1.341 |
| **Q5−Q1 spread** | **0.392** | **0.396** | **0.435** |

The blend beats either alone by ~10%. **Ship the cross-sectional signal on day
one, add the time-series signal as history accumulates, then blend.** This
removes the day-one blocker entirely.

Storage needed for the time-series path: per ticker daily `iv30` ex-earnings
(504d), `iv60`/`iv90` (504d), Yang-Zhang `rv20` (504d), daily OHLC (756d — YZ
needs O/H/L/C), 25Δ put/call/ATM IV (252d), earnings dates, plus a row per
emitted signal with its realized outcome. **Minimum viable: 252 trading days of
`iv30` + OHLC.** Below ~120 days, surface IVR as *provisional* rather than
silently computing it on a short window.

### Skew — steep put skew HURTS a put credit spread

This inverts the common intuition and it is mechanically verifiable on any chain,
so it belongs in the engine explicitly.

A put credit spread sells K₁ and buys K₂ < K₁. Under put skew, **K₂ — the
further-OTM leg you BUY — carries the higher IV.** Steepening skew therefore
raises the price of the leg you buy by more than the leg you sell:

| Structure | Skew exposure | Steep put skew is… |
|---|---|---|
| Naked / cash-secured put | short skew | **good** — genuinely more premium |
| **Put credit spread** | net **long** skew at the wing | **bad** — compresses credit/width |
| Call credit spread (index) | index call skew slopes down, so the bought leg is *cheaper* | **good** — enhances credit |

**So do not gate on "high skew = more premium."** Instead, price the same
structure with `IV = IV_ATM` at both strikes and compare to the real quote. That
difference *is* what skew is costing or paying you on this specific structure —
a directly meaningful number, unlike a raw skew reading.

> **⚠️ Measure it by pricing the legs directly, NOT by integrating `N(−d2)`.**
> The identity `C(W) = ∫ N(−d2) dK` holds only at **flat** vol; along a smile the
> total derivative picks up a `vega · dσ/dK` term. Integrating with a per-strike
> vol reports skew as *paying* +13% on a put credit spread — the exact opposite
> of the truth. Direct Black-Scholes leg pricing gives −3.2% and reconciles with
> the quoted mid. Found during implementation.

Measure skew as `RR25 = IV(25Δ put) − IV(25Δ call)` (equity convention, positive
= put bias) and **name the field for the convention** (`rr25_put_minus_call`) —
FX uses the opposite sign, and a silent sign flip inverts every downstream gate.
Use forward moneyness `x = ln(K/F)`, and normalise by `√T` (`x / (σ_ATM·√T)`)
before comparing slopes across DTE — raw log-moneyness slope decays mechanically
with maturity, so a 7-DTE and a 45-DTE slope are not otherwise comparable.

Follow ORATS' *relative* framing rather than absolute levels: percentile-rank the
constant-maturity slope against its own trailing year, and compare against a
peer ETF. "Skew is rich versus its own history" is defensible; "skew is high" is
not.

> Two cautions. **Cboe's SKEW index is mid-redefinition** — a 2025 consultation
> proposes abandoning the moment-based methodology for a 25-delta differential,
> with full history recalculation, so any threshold calibrated to its historical
> 101–147 range will break. And there is credible published work
> (Kozhan–Neuberger–Schneider) arguing the skew premium is **not separable** from
> the variance premium — i.e. selling skew adds no independent edge. Treat skew
> as a regime variable, not a standalone signal.

### Term structure and the volatility risk premium

The VRP is the actual source of edge, and it is well measured on the index —
SPX 1990–2025: **average +3.0 vol points, positive 85% of the time, Sharpe
0.62**, stable across decades.

**Index VRP exceeds single-name VRP**, because index IV embeds a *correlation*
risk premium on top of the variance premium. That is a structural argument for
preferring index spreads — the edge is not incidental. Simmer targets single
names by design, so it should be honest that it is fishing in the weaker pool and
lean harder on the structural gates to compensate.

Backwardation (`VIX/VIX3M > 1.00`) is a **sizing** question, not a binary gate —
it carries both the highest expected return *and* the largest drawdowns:

| VIX/VIX3M | Action |
|---|---|
| < 0.95 | Contango — full size |
| 0.95–1.00 | Transition — reduce size, require wider credit |
| > 1.00 | Backwardation — significant size reduction, materially larger credit/width |
| > 1.10 | Severe stress — flat or hedged only |

**Match horizons in calendar days.** IV30 is 30 *calendar* days; pairing it with
an RV computed over 30 *trading* days (≈42 calendar) is a widespread silent bug.

Cross-check the RV leg: if Yang-Zhang shows edge but zero-mean close-to-close
does not, the "edge" is an overnight-exclusion artifact. Require agreement.

### Expected move and strike placement

Two standard methods; compute both and take the wider (conservative):

```
EM_sigma     = S × σ_atm × sqrt(DTE / 365)     # 1 standard deviation
EM_straddle  = 1.2533 × ATM_straddle_mid       # straddle → 1 SD
```

⚠️ **The common shortcut is wrong, and the error is ~20%.** `straddle / S` is the
**mean absolute deviation**, not one standard deviation. For a Gaussian,
`E|X| = σ·sqrt(2/π) = 0.7979σ`, so:

```
straddle / S  =  0.7979 × (1 SD)          →   1 SD  =  1.2533 × (straddle / S)
```

Most published "implied move" figures — SpotGamma's included — are the **raw ATM
straddle**, i.e. the MAD, which sits ~20% *below* 1 SD. The widely-quoted
`0.85 × straddle` is a convention with no derivation behind it. Using the raw
straddle as if it were a 1-SD band places short strikes systematically too close.

This also corrects a widespread claim: "price stays inside the implied move ~70%
of the time" sounds like edge, but the Gaussian baseline for a **1-SD** band is
**68.3%** — and for a `straddle/S` band only **57.5%**. Frequency statistics
quoted against the wrong null systematically flatter premium selling.

### Probability — three corrections to rules everyone repeats

```
|Δ_put| = N(−d1)          d1 = [ln(S/K) + (r−q+σ²/2)T] / (σ√T)
P(ITM)  = N(−d2)          d2 = d1 − σ√T
```

**1. Delta ≠ P(ITM).** `N(−d2) > N(−d1)` always, and the gap scales with σ√T.

**2. Probability of touch is `≈ 2 × N(−d2)`, NOT `2 × delta`.** The exact
first-passage form for GBM (ν = r − q − σ²/2, b = ln(B/S), s = σ√T):

```
down-barrier:  POT = N((b − νT)/s) + e^(2νb/σ²) · N((b + νT)/s)
```

Measured across IV/DTE/strike, `POT / N(−d2)` lands in **1.81–1.99** (good), but
`POT / |delta|` ranges **2.05–2.90**. **The folk rule understates touch risk by
5–45%, worst exactly where it matters — high-IV names and longer DTE.**

**3. POP must be evaluated at the breakeven, not the short strike.**

```
BE_put_spread = K_short − credit
POP = P(S_T > BE) = N(d2) with K := BE, σ := IV interpolated at BE
```

**Short-strike rule — and a correction to an earlier draft of this spec.**

An earlier version said "place the short strike outside BOTH the 1-SD expected
move AND the structural wall, whichever is further." **That is not simultaneously
satisfiable with the 0.20–0.35 delta band**, because the 1-SD point sits near
16Δ — which the delta gate itself vetoes. It is the *same* contradiction
documented above for "⅓ width at 16 delta", reintroduced two sections later.

The resolution, as implemented:

1. **The delta band is the hard gate and wins.** Candidates are built at the
   delta target (0.25–0.30) and vetoed outside 0.20–0.35.
2. **The expected-move and wall barriers are honoured *within* the band** — if a
   strike inside the band also clears them, take it.
3. **Otherwise keep the delta-target strike and let the expected-move-headroom
   component score it down.** A candidate that can't reach the barrier isn't
   rejected outright; it's just worse, which is what a soft component is for.

Consequence worth knowing: inside a 0.20Δ floor a candidate reaches at most
~0.84 EM, so scoring "full headroom" at 1.5 EM would be unreachable by
construction and silently cap the composite ~12 points below 100. **Full headroom
is therefore 1.0 EM, not 1.5.**

Then verify POP at the breakeven.

### The result that should drive the whole engine

**Under the risk-neutral measure, using the chain's own IV, the exact EV of any
credit spread priced at mid is EXACTLY ZERO.** Verified by numeric payoff
integration across multiple strikes.

Two consequences, and they are not optional:

**a) The naive binary EV formula is structurally biased and must not be used.**
`EV = POP × credit − (1 − POP) × maxloss` returns −0.20, −0.21, −0.13 on spreads
whose true EV is 0.00 — because it treats everything below breakeven as a *full*
max loss, ignoring the partial-loss zone between breakeven and the long strike.
**Integrate payoff × probability in $0.01 increments** (Option Alpha's published
method).

**b) All edge comes from the gap between implied and subsequent realized vol.**
If you price probabilities off the chain's IV, EV is zero by construction. Option
Alpha feed **historical** volatility into their probability engine precisely to
avoid this tautology. Simmer must do the same.

EV as a fraction of max risk, 30Δ short, 5-wide, 45 DTE:

| relative VRP (IV/RV − 1) | 10% | 15% | 20% | 25% |
|---|---|---|---|---|
| **EV / max risk** | ~3.5% | ~5.4% | ~7.4% | ~9.6% |

This is nearly invariant across IV *level* (20%–80% IV all land within ~0.7pp at
constant relative VRP) — **which is why the VRP gate must be a ratio, not vol
points.** An absolute "IV − HV > 5 points" rule passes every high-IV name and
rejects every low-IV one for no economic reason.

**Show the user two POP numbers: market-implied (chain IV) and forecast (our RV
forecast). The gap between them is the edge. If they are equal, there is no
trade.**

### Credit-to-width and short delta are not independent

A derived structural bound that resolves a contradiction in common advice:

> `C(W) = ∫₀^W N(−d2)(K_short − u) du`, so **C/W is the mean of `N(−d2)` over the
> spread's strike interval, and therefore `C/W < N(−d2)(K_short)` strictly**,
> approaching it as W → 0.

**Maximum achievable C/W = P(short strike finishes ITM) = 1 − POP_short.**

| K_short | \|Δ\| | N(−d2) | C/W @ W=1 | W=5 | W=10 |
|---|---|---|---|---|---|
| 97 | 0.366 | 0.407 | 0.388 | 0.316 | 0.238 |
| 95 | 0.295 | 0.332 | 0.314 | 0.248 | 0.181 |
| 90 | 0.146 | 0.172 | 0.159 | 0.115 | 0.077 |

**Therefore "collect ≥ ⅓ of the width" and "sell the 16-delta strike" are
mathematically incompatible.** A 16Δ short caps out at C/W ≈ 0.19 at 30% IV — at
*any* width. Collecting ⅓ requires short delta ≈ 0.33+ **and** a narrow spread.
This reconciles tastylive's own guidance, which pairs "1/3rd the width" with "~67%
probability of success" — those are *the same constraint*, and ⅓ sits exactly at
the feasibility boundary. The retail mashup of "⅓ width + 16 delta" is not
internally consistent.

**Engine implication: credit/width is a dependent variable. Fix short delta,
target C/W, solve for width.**

**And the C/W target must be a fraction of its own ceiling, not an absolute.** At
the optimal 25Δ the bound is ≈0.286, so an absolute 0.30 target is *infeasible* —
and chasing it drives the solver toward 1–2 wide spreads whose package bid/ask is
~8.9% of their own credit, tripping the very liquidity gate the target was meant
to support. As implemented: target `min(0.70 × bound, 0.30)`, and when the
absolute target is unreachable the engine says so in `avoid_if` rather than
silently retargeting.

### Optimal short delta — not where convention puts it

Simulated under stochastic vol at IV/RV = 1.25, managed at 50%-or-21-DTE:

| target Δ | EV/trade (% risk) | annualized | Sharpe |
|---|---|---|---|
| 0.05 | **−0.56%** | −21.9% | −0.36 |
| 0.10 | **−0.22%** | −7.4% | −0.09 |
| 0.16 | +0.32% | 9.3% | 0.09 |
| **0.25** | **+0.92%** | 23.0% | **0.18** |
| **0.30** | **+1.05%** | 24.3% | **0.18** |
| 0.35 | +1.10% | 23.9% | 0.16 |
| 0.45 | +0.46% | 8.9% | 0.05 |

**5–10 delta shorts are negative-EV** — the classic pennies-in-front-of-a-
steamroller result, quantified. **Target 0.25–0.30 delta**, and gate short delta
to the 0.20–0.35 band.

### Structural walls — the strongest external validation available

SpotGamma publishes dated, sample-specified hit rates for SPX (10 May 2019 –
28 May 2024). These are the only published, verifiable statistics found in the
entire survey, and they justify weighting walls heavily:

| Level | Statistic | Rate |
|---|---|---|
| **Call Wall** | sessions where the intraday high did not exceed it | **83%** |
| **Call Wall** | sessions closing below it | **88%** |
| **Put Wall** | sessions where the intraday low did not break it | **89%** |
| **Put Wall** | sessions closing above it | **93%** |
| Volatility Trigger | 5-day realized vol, opens **above** vs **below** | **13%** vs **18%** |
| Volatility Trigger | 1-day return stdev, closes above vs below | **0.9%** vs **1.3%** |

That last pair is a ~1.4× realized-vol regime shift across a single level — a
legitimate basis for a **conditional** weight: the same candidate should score
differently depending on which side of the gamma-flip level spot sits.

EdgeLane already computes bilateral walls with strength tiers (`walls.py`), so
this is reuse, not new math. Note the SPX rates are index statistics; single
names are noisier — treat them as an upper bound on confidence.

### Composite score

```
readiness = 100 × Σ(wᵢ · componentᵢ) × regime_multiplier
```

| Component | Weight | Contents |
|---|---|---|
| **Structural safety** | 0.30 | Short-strike distance beyond wall + wall strength tier + which side of gamma flip |
| **Expected-move headroom** | 0.20 | Short strike vs max(EM_straddle, EM_sigma), in σ units |
| **Volatility richness** | 0.20 | Dual IVR + IVPct condition, IV/HV ratio, term-structure slope |
| **Credit quality** | 0.15 | `Alpha = EV / MaxLoss`, credit/width ratio, POP |
| **Liquidity quality** | 0.10 | Spread **in IV points** (ORATS `mwAdj30` approach), OI depth, size at touch |
| **Sentiment / flow lean** | 0.05 | Side selection only — see the asymmetry rule below |

Weights live in `simmer_config.py` and must be tunable without a code change.

**`Alpha = EV / MaxLoss`** is Option Alpha's published ranking metric and the
only composite any surveyed platform documents. It is risk-normalized — $5 EV on
$50 max loss ranks identically to $25 EV on $250. Compute EV by integrating the
payoff across the full profit/loss range in $0.01 increments rather than using a
three-point approximation.

**Liquidity as a soft multiplier, not only a gate.** ORATS' published
`confidence` field derives a 0–1 data-quality weight from option count and
bid/ask width, and degrades a candidate's score by measured quote quality rather
than vetoing it. Expressing spread **in IV points** rather than dollars is the
one genuinely professional formulation found in the survey — it normalizes across
price levels and DTE. Adopt both.

### Squeeze risk — a call-side veto (v1.1)

The product's core loop is: *a name gets hyped, IV goes rich, we sell it.* But
hype is also when the tail is fattest, and a heavily-shorted name has a
**mechanical amplifier on upside moves**.

```
if days_to_cover >= SQUEEZE_DTC_VETO:      # config, start ~7
    block bear_call and the call side of an iron condor
    bull_put remains eligible
```

Asymmetric on purpose: forced covering only pushes price **up**, so it threatens
the call side alone. See
[Short interest](#short-interest--free-and-the-one-squeeze-guard-deferred-to-v11)
for sourcing and the daily-short-volume caveat.

### Market regime — the put-side guard

**The most dangerous property of this product: a crash is when IV is richest, and
the engine hunts rich IV.** Left alone it would look at a post-bad-CPI tape and
see "IV rank 95, premium fat, expected move wide, strikes comfortably far away"
and sell a bull put spread into a falling knife. Post-shock IV is **compensation
for genuinely elevated risk, not mispricing** — the same sign error as "IV
crushed after earnings, so sell now."

No sentiment input is needed to detect this. A macro shock leaves three *priced*
fingerprints, computed **once per sweep at the index level**, not per ticker:

| Fingerprint | Risk-off when | Why it works |
|---|---|---|
| **Term structure** | `VIX / VIX3M > 1.00` | Front end inverts because the market expects near-term realized vol to exceed longer-term — and it's usually right |
| **Index put skew** | 25Δ put/call skew steepening vs its own trailing distribution | Mechanically compresses put-spread credit: the further-OTM leg you *buy* gets expensive faster than the one you sell |
| **Gamma flip** | Index spot below the volatility trigger | Realized vol ~18% below vs ~13% above; 1-day return stdev 1.3% vs 0.9% |

Acting asymmetrically — the mirror of the short-interest veto:

```
risk_off  → suppress bull_put and the put leg of iron condors
            (selling into continued selling); bear_call stays eligible
stressed  → hard cap on total concurrent open positions
```

> **Index products are excluded from *trading*, not from *data*.** The regime gate
> requires SPY/QQQ/VIX chains every sweep. Do not remove that fetch when
> implementing the index exclusion — they are separate concerns.

**Two honest limits.** These describe *state*, not warning: spot below the gamma
flip means you are already through it. That is fine for the question actually
being asked ("should I open a position right now?") but it is not an early
warning and must not be presented as one. And `VIX/VIX3M > 1.00` is a fairly high
bar — a moderately bad print can drop the index 1.5% without inverting the curve,
which hurts a bull put without tripping the gate. Treat the bands as **sizing**
first and a veto only at the extreme, per the term-structure section.

### Sector dislocation — the cross-sectional check

The regime gate is index-level, and **we trade single names**. A sector shock —
an export restriction hitting AI memory, say — can tank SNDK and MU while
VIX/VIX3M barely moves and the index gamma flip is untouched. None of the three
fingerprints sees it.

That is the genuinely dangerous case, because on the name itself the shock looks
like *opportunity*: IV spikes, so IV/RV widens, so the VRP gate opens further. No
filing, so no catalyst veto. No index stress, so no regime veto. **Rich premium,
no red flags.** Only the per-ticker news-velocity detector guards it, and that is
a soft suppressor rather than a hard gate.

The fix falls out of the union-of-watchlists architecture for almost nothing —
every watched name is already computed in one pass:

```
if (names_with_IV_spike / names_watched) > DISPERSION_THRESHOLD
   and index_regime == calm:
       → sector dislocation; suppress the affected cluster
```

Cluster membership can start as a simple sector tag and improve later with the
pairwise correlation matrix (computable from the OHLC already stored for
Yang-Zhang). This is the same machinery as the concurrency flag: **many names
going "ready" together is one bet, not many**, and many names spiking IV together
without index stress is one shock, not many.

### Sentiment's constrained role

Per the sourcing section: sentiment **selects the side and can veto — it never
promotes.** Concretely:

- A ticker never becomes "ready" *because* sentiment is positive.
- Fresh negative sentiment **blocks bull put spreads** on that name (persistent
  downward drift, half-life ~7 weeks).
- Fresh positive sentiment does **not** symmetrically block bear calls, because
  positive sentiment decays with a ~1-week half-life and is gone by week three.
- A velocity burst above `ALERT_P` **suppresses the score** regardless of
  direction — unpriced uncertainty is the enemy of a premium seller.

This asymmetry is not arbitrary; it follows directly from Heston & Sinha's
positive/negative persistence split.

### Earnings and IV crush — why Simmer avoids rather than harvests

The requirements mention usefulness "pre/post earnings". The research points
firmly the other way, and this is worth stating because it is counter-intuitive.

**The crush is real, large, and largely knowable in advance.** IV falls after
earnings in **97.3%** of cases (ORATS, n=1,978) and the median removable
"earnings hump" in 30-day IV has stayed in a tight **18.4%–20.6%** band year over
year. It follows a clean `1/τ` law:

```
IV(T)² = σ² + σ_e²/(T − t)        # σ_e = one-shot jump SD, NOT annualized
crush  = 1 − sqrt(1 − σ_e²/(IV²·τ))
```

With σ = 30%, σ_e = 5%: **−70%** at 1 DTE, −36% at 7, −13.5% at 30, −4.6% at 90.
So **60–70% of the crush lives in the first expiration and it is exhausted by
~90 DTE.** Compute it per-expiration from σ_e; never apply a flat percentage.

**But predictability is not edge, because it is priced.** Three findings kill the
naive "sell into earnings" case:

1. **The gross edge is 2–5% of straddle value** (ORATS: long straddles across the
   event returned −2% to −5% over 12 quarters). Single-name earnings straddles
   routinely carry 1–3% bid/ask *and you cross it twice*. **The measured edge is
   at or inside round-trip transaction cost.** Any model assuming mid-price fills
   will show an edge that does not survive execution.
2. **It may be a model artifact.** Leung & Santoli show that under Black-Scholes
   the implied earnings move looks 15–25% rich, but under a **stochastic-vol**
   model the jump risk premium essentially vanishes (σ_e^P/σ_e^Q ≈ 0.99–1.11
   across five IBM quarters). The apparent richness is the 2-point estimator
   misattributing ordinary term-structure backwardation to the announcement.
3. **The payoff shape is hostile.** ~55% win rate, positive mean, but average
   loser exceeds average winner and single events reach −187%. A negative-skew
   carry trade into a binary is exactly what a "consistent income" product should
   not be doing.

**Therefore: earnings stays a hard gate, not an opportunity.** Simmer blocks the
tenor rather than trying to harvest the crush.

**Two corollaries that do matter:**

- **"IV crushed, so sell now" has the sign backwards.** Post-crush IV *is* the
  ex-earnings floor — you'd be selling ordinary vol at ordinary levels with no
  event edge, and realized vol is depressed too, so the ratio is unchanged.
- **The clean window is roughly T+5 to T+45** for a quarterly reporter. Before
  T+5 the crush is still completing (~28% arrives over T+1 to T+5); after ~T+45
  the *next* print starts inflating the term structure, and essentially the
  entire rebuild happens inside the last two weeks. Simmer should prefer this
  window and say why.

### Early-assignment risk

Relevant because Simmer sells spreads on dividend-paying equities. Early exercise
of an American call is only ever rational immediately before an ex-dividend date,
and the exact condition is:

```
D > P + K·(1 − e^(−r·τ))        # exact
D > P + K·r·τ                   # linearized
```

i.e. **assume assignment when the short call's extrinsic value drops below the
dividend.** Note the rate term cuts *against* exercise — higher rates make early
assignment less likely for a given dividend.

The consequence people forget: being assigned on a short call leaves you **short
the stock**, and if you are short through the ex-date **you owe the dividend** —
on top of the forfeited extrinsic. Simmer should flag any candidate whose short
call goes ex-dividend inside the tenor, and surface the extrinsic-vs-dividend
comparison rather than just a delta.

### Position management rules (surfaced with every suggestion)

Standard premium-selling practice, shown in the UI so the user knows the exit
before entering:

- **Close at 50% of max profit** — the canonical profit target.
- **Manage at 21 DTE** regardless of P&L — gamma risk accelerates sharply
  inside three weeks.
- **Stop at 2× credit received.**

Simmer does not place or manage orders (that's Torque), but it records these
targets in the suggestion payload so the hand-off carries them.

### Honest limitation

Nobody publishes a multi-factor weight vector — Option Alpha's `EV/MaxLoss` is
the only documented composite in the industry, and it is deliberately simple.
Building a weighted composite puts Simmer ahead of every published platform, but
it also means **there is no external benchmark to validate against.** The weights
above are reasoned starting points, not fitted parameters. The
`simmer_outcomes` table and its calibration loop are what turn them into
something defensible — treat the initial weights as a hypothesis to be measured,
and say so in the UI.

## DTE-tiered rules + debit handoff


**Status: tier LOGIC built + tested; intraday DATA PATH deferred.** The
DTE-tiered gates, vol references, catalyst-weight-by-DTE, structure steering and
debit-handoff notice (§1–6) are implemented in `simmer_engine.py` /
`simmer_config.py` as a pure function of (inputs, cfg) and covered by
`tests/simmer/test_dte_tiers.py`. They activate only when a caller injects the
short-tenor inputs (`research.rv_intraday`, `research.iv_change`); with those
absent, every tier falls back to today's daily path (6–45 DTE byte-identical).
**Not yet built:** the intraday OHLC + IV-snapshot capture that would feed those
inputs in production (see Prerequisite), and per-DTE-bucket paper calibration of
the thresholds. Sibling of Part III → "Earnings analyzer" and the (future) debit mode.
One doc — each tier / topic is a section below.

### The problem this fixes

Simmer applies **one daily-timeframe vol model to every expiry**:

- **RV = 20-day Yang-Zhang** (`simmer_config.VOL.yz_window = 20`, daily bars).
- **IV percentile = 252-day rank** (`iv_history_days = 252`); the engine notes
  "intraday recompute is meaningless" and only stores one daily `atm_iv`.
- The vol gates (`vrp_ratio_floor = 1.15`, `iv_percentile_floor = 40`) do **not
  branch on DTE** — there is no tenor-conditional path anywhere in the vol logic.

For a 0–1DTE that's a **timeframe mismatch**: a catalyst bar 1–2 days ago inflates
the 20-day RV and vetoes today's expiry (VRP < 1.15) even after the stock has
settled intraday, and a 252-day IV percentile can't see IV *richening today* into
a catalyst. NVDA on a catalyst day is the canonical case: 20-day RV ≈ 36%, VRP
0.94, IVP 0 → double veto, on a read that isn't the right one for a 0DTE.

### Prerequisite (the real blocker) — intraday data path

> **Status (shipped):** the intraday feed now populates `research.rv_intraday`
> (annualized RV from today's 5-min OHLC via the Yahoo v8 chart) and
> `research.iv_change` (change vs the session's first ATM-IV snapshot, stored in
> `simmer_iv_intraday`). The watcher fetches both ONLY during market hours; the
> Tradier provider has no intraday endpoint, so under it the short tiers keep
> falling back to the daily gates. Knobs live in `simmer_config.INTRADAY`.

The tiers below need data Simmer does **not** currently collect. Today the sweep
ingests **Yahoo daily bars only**: no intraday OHLC, no intraday IV snapshots.
Before any 0–5DTE rule can compute:

1. **Intraday OHLC** (e.g. 5-min bars, session-to-date) → an intraday realized-vol
   estimate for the short-tenor VRP.
2. **Periodic IV snapshots** (ATM IV every sweep, stored with a timestamp) → an
   **IV-change / richening** signal (is IV rising into the catalyst, or bleeding
   out post-event?). This is distinct from the 252-day percentile and must not
   replace it — it's a *second lens* for short tenors.

Until this path exists, 0–5DTE tiers can't be honestly gated; the daily gates
stay in force and keep vetoing (which is the safe default).

### Tiers overview

| Tier | RV reference | IV reference | Catalyst weight | Default stance |
|---|---|---|---|---|
| **0–1 DTE** | intraday realized (today's range) | IV-change (richening) + level | **highest** | gamma-dangerous; sell only on a clean intraday-VRP + rich/rising IV + strike beyond the expected intraday move & GEX wall |
| **2–5 DTE** | blend: intraday + short (3–5 day) RV | IV-change + short percentile | **high** | transitional; catalyst still dominates, term structure starts to matter |
| **6–21 DTE** | 20-day YZ (current) | 252-day percentile (current) | medium | the theta sweet spot — current daily gates are appropriate |
| **22–45 DTE** | 20-day YZ (current) | 252-day percentile (current) | low | standard credit; catalyst mostly priced/irrelevant to the drift |
| **> ~45 DTE** | — | — | — | **credit discouraged** → debit handoff (see below) |

### Section 1 — 0–1 DTE

The most different trade; deserves the most separate logic.

- **VRP is intraday, not 20-day.** Compute a same-session realized vol (intraday
  OHLC) and compare to the 0DTE ATM IV. A stale multi-day RV must not gate a
  0DTE. Keep a floor, but on the *right* timeframe.
- **IV rising is a GO, not a veto.** If IV is *richening* into a live catalyst
  (positive IV-change signal), that's premium getting fatter to sell — the
  opposite of the current "IVP = 0 → veto." Gate on IV-change + absolute level,
  not the 252-day percentile.
- **Catalyst carries the most weight here** (see Section 5): on a 0DTE the news
  read is a first-class input to *side + strike*, not a 0.05 also-ran. A positive
  catalyst that already moved the stock → bull put **below** the move, beyond the
  GEX put wall and outside the expected *intraday* move.
- **EV/scoring uses the same intraday RV as the gate.** When `rv_intraday` is
  present, it becomes the `rv_forecast` that drives EV, the POP edge and the
  credit-quality score — the *same* reference the intraday VRP gate reads.
  Gating on intraday RV but scoring EV off the stale 20-day RV would
  manufacture a `no_forecast_edge_over_market_iv` exactly where the intraday
  gate found edge. An explicitly injected `rv_forecast` still wins; daily YZ is
  the fallback when no intraday RV is supplied.
- **Hard guardrails (non-negotiable for 0DTE):** defined-risk vertical only;
  short strike beyond the intraday expected move AND the GEX wall; an intraday
  **time-stop** and a **delta/loss stop** (gamma can run the short strike fast);
  skip on a velocity burst (unpriced two-way risk).

### Section 2 — 2–5 DTE

A progression, not a copy of either neighbor.

- **RV = blend** of the intraday estimate and a short (3–5 day) realized, so a
  single catalyst bar doesn't dominate but recent movement still counts.
- **IV** = IV-change signal + a short-window percentile (not the full 252-day).
- **Term structure earns its keep:** `term_slope = iv_far/iv_near`. Backwardation
  (near IV > far, slope < 1) = the market pricing near-term stress → a sellable
  spike *if* it's compensated; contango = calmer. Weight it more than at 0DTE
  (where there's barely a term to speak of).
- **Catalyst weight: high but decaying** (Section 5).
- **RV = the same blend for both gate and score:** the intraday+YZ blend that
  feeds the 2-5 VRP gate is also the `rv_forecast` driving EV (see Section 1),
  unless a caller injects an explicit `rv_forecast`.

### Section 3 — 6–21 DTE (the theta sweet spot)

The current engine is already right here — this section exists to say *don't
change it*. 20-day YZ RV and 252-day IV percentile are the correct references at
this tenor; theta decay is meaningful; catalyst effect on the drift is fading.
Standard `vrp_ratio_floor`/`iv_percentile_floor` gates apply unchanged.

### Section 4 — 22–45 DTE (standard credit)

Same daily gates. Catalyst weight is low: by this tenor a known catalyst is
priced and the edge is structural (VRP + walls), not directional. No special
logic; this is the baseline the other tiers are measured against.

### Section 5 — Catalyst weight as a function of DTE

A catalyst's relevance to a *credit* trade is inversely related to tenor: it
matters enormously at 0DTE (you're trading the event window itself) and little at
45DTE (priced, and the drift washes out). So the news/earnings contribution
should **scale down with DTE** rather than be a flat 0.05:

- A **decay schedule** (illustrative, to be paper-calibrated — not final numbers):
  0–1DTE heaviest, tapering to ~current weight by ~21DTE, ~zero by 45DTE.
- Applies to **both** the news `sentiment_lean` and the earnings fold — the same
  event should not lift a 45DTE the way it informs a 0DTE.
- **Direction still never *promotes* a credit sell on its own** (that boundary
  holds); higher weight means catalyst can veto/steer *harder* at short tenor and
  drive side + strike, not that it becomes a buy signal.

### Section 6 — Longer-DTE credit → warn / hand off to debit

Your point: past a certain tenor, **selling a credit spread stops making sense** —
theta bleed is too slow to be the edge, and a catalyst can swing the whole
position the other way before decay does anything. At that tenor the *same*
conditions Simmer keeps vetoing on (cheap IV, live catalyst) are a **debit /
directional** setup, not "nothing here."

- **Trigger:** the user pins (or the auto-pick lands on) a **long tenor** — first
  cut ~**> 21 DTE**, firmly by **> 45 DTE** — **and** either IV is cheap
  (low percentile / VRP < 1) or a live directional catalyst is present.
- **Behavior:** instead of a bare veto, surface a **non-blocking notice**: *"At N
  DTE, credit theta is thin and a catalyst can overwhelm it — consider a **debit**
  (directional) structure."* Informational, like `avoid_if` — never auto-places
  anything.
- **Boundary:** a debit play needs a **direction call**, which Simmer deliberately
  does not make — that's Matrix's dealer-GEX bias engine (or the earnings
  analyzer). So this is a **handoff**, not a new Simmer forecast. The full debit
  mode is its own spec; this section only defines the *warning + handoff trigger*.

### Calibration (prerequisite before any tier ships)

Every threshold above (intraday VRP floor, IV-change cutoff, the catalyst decay
curve, the debit-handoff DTE line) must be **paper-calibrated per DTE bucket**
through the `simmer_outcomes` harness — win-rate / EV by tenor — not guessed. 0DTE
especially: no short-tenor cutoff goes to real money on intuition. This mirrors
the earnings-mode step-zero.

### Phasing

1. **Intraday data path** — capture intraday OHLC + timestamped ATM IV snapshots
   (the prerequisite; nothing else computes without it).
2. **Tier plumbing** — DTE-tiered vol references + gates (Sections 1–4), behind
   the existing gates so behavior is opt-in and comparable.
3. **Catalyst decay by DTE** (Section 5).
4. **Debit handoff notice** (Section 6) — informational only.
5. **Per-bucket paper calibration** → promote a tier from advisory to gating.

### Known limits

- **The "0-1" tier is effectively a 1-DTE tier today.** Time-to-expiry is
  CALENDAR-DTE (`t = dte / 365`), so a *pure* 0DTE means `t = 0`: the greeks
  degenerate (`d1/d2` collapse to a step function, every |delta| snaps to 0 or
  1), no strike falls in the 0.20-0.35 short-delta band, and `build_candidate`
  finds nothing to sell. So the intraday branch is exercisable only from ~1 DTE
  up until a **sub-day, fractional time-to-expiry** is available. A true
  intraday 0DTE (hours-to-expiry) needs that fractional `t`, which is part of
  the deferred intraday data path (the same prerequisite as `rv_intraday` /
  `iv_change`). Until then, treat "0-1" as "the shortest honestly-priceable
  tenor," not literal same-session expiry.

### Open decisions

1. Exact tier boundaries (0–1 vs 2–5 vs 6–21 — the seams are judgment calls).
2. The catalyst decay curve shape (linear vs exponential) — falls out of calibration.
3. The debit-handoff DTE line, and whether it's DTE-only or DTE × (cheap-IV | catalyst).
4. Intraday bar granularity (5-min vs 15-min) and IV-snapshot cadence vs the sweep.

## Earnings analyzer


A standalone, opt-in "earnings mode" for Simmer. It lets Simmer **sell fat premium
into earnings** with the homework done first, instead of hard-vetoing every expiry
that falls in an earnings window.

Status: **phases 1–2 shipped** (news-only bias in `earnings_engine.py`, folded into the
sweep as a factor); **phases 3–4 not built** (fundamentals, run-up mode). Supersedes the
unconditional catalyst veto for *earnings* (SEC 8-K / macro gates are unchanged).

### Why

The current catalyst gate hard-vetoes any expiry inside an earnings window. The
original spec (Appendix A L31–33) only ever asked for a *caution*
— "never sell inside an **unpriced** catalyst window **unless IV rank is
astronomically high**." "Unpriced" means the event isn't reflected in IV/premium yet
(no compensation) — not that quotes are missing. So earnings should be a **flagged,
homework-gated opportunity**, not a block.

### Boundary (the key decision)

A separate module — the analyzer does the **verdict**; Simmer keeps the **options**.

| Earnings analyzer (`earnings_engine.py`) | Simmer (unchanged core) |
|---|---|
| Input `(ticker, expiry)` | Owns chain, strike selection, premium, IV/skew |
| Output `{go, direction, confidence, rationale}` | Picks the structure/strikes leaning the analyzer's direction |
| News + sentiment → directional bias | Confirms premium is rich enough, scores it |
| **Never touches options data** | **Never forms fundamental bias** |

Decoupled like `strike_profiles` / `torque` already are: earnings is a plug-in Simmer
*calls*, not code tangled into the 5-min sweep.

### Dependencies

- **Reuse** — Alpaca (news) + Gemini (bias synthesis). No new keys for a news-driven bias.
- **Not needed** — options data (Simmer's side); Google Search (optional; the news feed covers most).
- **New, deferred** — a consensus estimates/guidance feed (EPS / revenue / guidance / price targets) for a real fundamental read. Phase 3 only.

Note: historical earnings-move is **not** a decision input (past move ≠ future move) —
at most a small cautionary label.

### Trigger

Simmer already resolves each expiry's earnings window (catalyst data). When an expiry
falls inside it, Simmer calls the analyzer instead of vetoing.

### Cache

Own table `simmer_earnings_bias`, keyed by `(symbol, earnings_date)`:
`{ direction, confidence, go, rationale, computed_at }`. Quarterly cadence — no reason
to touch the sweep. The card toggle **never deletes** this; it only decides whether the
verdict feeds the score, so flipping back is instant.

### Score hook

Earnings bias enters the composite score as a **weighted component** (like
sentiment / regime), **never a veto**:
- Aligned bias + rich IV/skew → lifts the score.
- Mixed / low-confidence signals → stays flagged, not sellable.
- Toggle **off** → recompute the score **without** the earnings component (weights
  renormalized); the cached analysis is untouched.

### Card UX

An **"Earnings" toggle auto-appears only** when the expiry is in an earnings window.
- **On** (default TBD) → bias folded into the score; the card shows the earnings read.
- **Off** → plain ex-earnings VRP score, so you can compare.
- Flipping back is instant (cached), no rerun.

### Division of labor (important — Simmer is NOT a direction forecaster)

Simmer decides **WHEN** a name is conditioned to sell premium, picks the **structure
from dealer positioning** (GEX/put-call walls, expected move, regime) and manages the
trade. It does **not** forecast fundamental direction, and it must not become a
signal/analysis terminal — that is edgelane-matrix's job.

So the *directional bias* for the earnings play comes from a **dedicated source**, not
Simmer inventing it:
- **The earnings analyzer** (this doc) supplies the news/sentiment/fundamental read.
- **Future option:** leverage **edgelane-matrix's bias engine** (its dealer-GEX +
  confidence scoring is more developed) rather than duplicating it in Simmer.

Simmer then maps that bias onto side + strikes + timing + guardrails. Symmetric by
design: **bullish read → bull put; bearish read (miss / guidance-cut narrative) →
bear call;** murky → no play.

### Phasing

1. **Analyzer module + cache table** — news + sentiment bias only. ✅ shipped.
2. **Integration — earnings as a folded factor** ✅ shipped. The sweep runs the
   `consider` view by default (bias folds, no hard earnings veto); a `no-go` /
   cold-cache read HOLDS the name back so it can't reach "ready". The card shows
   both verdicts (`consider` + `ignore` via `earnings_alt`) and the toggle is a
   pure display swap persisted in localStorage — no re-analysis. **Alerts: an
   earnings-window name that genuinely reaches "ready" (a consider+go run-up play)
   DOES fire an alert + email** (`process_alerts`), carrying the "close before the
   print" label so it's never mistaken for a hold-through. The `held_back` cap is
   the safety: a no-go / cold-cache read stays below the ready band, so only a
   deliberate go read can notify. (Earlier this path skipped all earnings-window
   names; that starved an earnings-heavy watchlist of alerts, so it was changed to
   alert-with-label.)
3. **Fundamentals (later)** — add consensus estimates / guidance / price targets for a
   stronger read (the `source` field distinguishes news vs news+fundamentals).
4. **Earnings run-up mode — "sell the drift, close before the print"** (future; the real
   payoff of the analyzer). A NEW structure/management mode, not a change to the
   hold-through veto (which stays correct):
   - **Enter T-1 / morning of earnings → force-close BEFORE the announcement.** Never
     hold the binary gap; the analyzer's *direction* is edge for the pre-print drift, not
     the post-print gap (sell-the-news makes the gap ~unedgeable).
   - **Bias source** = analyzer (or matrix), cross-checked against price/velocity/GEX so a
     bullish *narrative* on a chart already rolling over into the event does NOT fire.
   - **Guardrails (the whole point — avoid getting run over):**
     1. defined-risk vertical only (capped loss = width − credit; never naked);
     2. short strike far OTM, below support / the put-GEX wall AND outside the implied move;
     3. hard time-exit before the bell — no exceptions;
     4. stop while held (~2× credit, or short-strike delta breaching ~0.45);
     5. skip names already de-risking into the event (bullish fundamentals + bearish tape).
   - **Step-zero before any code:** the go/no-go **score threshold must be
     paper-calibrated** via the simmer_outcomes harness (win-rate/EV by score bucket) —
     no guessed cutoff to real money. It's a compound gate: analyzer confidence + `go` +
     signal consistency + Simmer's structural score, not one dial.

### Open decisions (before any build)

1. **Default toggle On or Off?** (Phase 2 shipped as On, on-demand only.)
2. Phase 4: **own earnings-bias analyzer, or call edgelane-matrix for the bias/structure?**
3. Phase 4: **the paper-calibration run** to set the score threshold — the prerequisite.

## Data sourcing

The governing principle, which inverts the priority implied by the requirements
doc: **the free signals are the ones with peer-reviewed support at our horizon;
the expensive ones have marketing support and no published evidence.** Build the
free stack first, prove a signal works, and only then pay for fidelity.

### Market data — provider switch (decided 2026-08-15)

Matrix and Torque already lean heavily on Tradier (120 req/min market data), and
Simmer's sweep should not become a chokepoint on that shared limit. Market data
therefore sits behind a **provider abstraction** with a config switch:

```
SIMMER_DATA_PROVIDER = tradier | yahoo      # edgelane_market.config, default tradier
```

**Honest sizing first:** at 20 tickers the sweep costs ~2–3 requests per symbol
per 5 minutes ≈ **12 req/min against the 120/min limit** — about 10%. The
chokepoint becomes real at 50–100 tickers, multi-expiry, or faster cadence. The
switch is future-proofing, not an emergency.

**Webull was evaluated and abandoned** (2026-08-15). Verified against the
installed SDK: its REST market data has **no greeks, no IV, and no open
interest** (`open_interest` exists only in the streaming protobuf). GEX walls
need OI and everything needs IV, so pure-Webull cannot drive the engine, and the
Tradier-OI hybrid wasn't worth its complexity. The SDK stays as a dependency for
per-user *brokerage* (Torque orders) only.

**Yahoo is the alternate provider.** Its unofficial options endpoint
(`query1.finance.yahoo.com/v7/finance/options/{symbol}`) returns, per contract:
strike, bid/ask/last, volume, **`openInterest`**, and **`impliedVolatility`** —
everything the engine needs, with greeks computed analytically from the supplied
IV. The v8 chart endpoint provides **daily OHLC**, which Tradier's client lacks —
upgrading Yang-Zhang to real high/low and letting outcomes fill `touched`. The
repo already talks to Yahoo (Torque's live spot).

Caveats, by design not afterthought:

- **ToS: unofficial, personal-use.** Fine for a personal deployment; must be
  revisited before Simmer is sold. Same posture as the Nasdaq earnings
  cross-check, and part of why `tradier` stays the default.
- **Auth churn**: cookie+crumb handshake, aggressive 429s. Graceful degradation
  only — a persistent 401/429 skips the symbol with a `data_quality` note, never
  crashes the loop, never retry-storms.
- **Stale IV on illiquid strikes**: clamp/reject IV outside [0.01, 5.0], reject
  bid=ask=0 contracts, stamp `data_quality` when >20% of a chain is rejected.

### Market data — Tradier (already owned)

Everything structural comes from the chain we already fetch. Per contract the
chain returns `bid, ask, last, volume, last_volume, bidsize, asksize,
open_interest, trade_date, exchange`, plus (with `greeks=true`) `delta, gamma,
theta, vega, rho, bid_iv, mid_iv, ask_iv, smv_vol`.

> Greeks and IV are supplied **courtesy of ORATS** and are *smoothed surface*
> values, not raw per-contract IV. Fine for wall detection and expected move;
> do not treat them as tick-accurate.

Rate limits: 120 req/min market data (production), 60 (sandbox).

### Options order flow — the significant finding

Tradier's **WebSocket market-events stream** (`wss://ws.tradier.com/v1/markets/events`)
accepts OCC option symbols and its `timesale` event carries **`bid` and `ask` on
every print**, plus `exch`, `size`, `seq`, and a `flag` field:

```json
{"type":"timesale","symbol":"SPY","exch":"Q","bid":"282.08","ask":"282.09",
 "last":"282.09","size":"100","date":"1557758874355","seq":352795,
 "flag":"","cancel":false,"correction":false,"session":"normal"}
```

That is precisely the input required for (a) quote-rule trade classification and
(b) multi-exchange sweep grouping — **included free with a funded brokerage
account**. This removes the need for any paid flow vendor.

Constraints to design around:

- **One streaming session at a time**; sessionid is valid ~5 min before connect.
- **Every OCC symbol must be named explicitly** — no wildcard subscription. Fine
  for a watchlist of near-the-money strikes; structurally rules out market-wide
  unusual-activity scanning.
- **No historical replay.** You record your own tape or you have nothing. *Start
  the recorder before building consumers* — every day of delay is history you
  cannot get back.
- Sandbox is 15-min delayed with no tick data, so this cannot be developed
  against sandbox.

**Required empirical test before relying on it** (~30 lines, must run during
market hours): subscribe to ~20 near-the-money SPY OCC symbols with
`filter:["timesale"]`, dump 5 minutes to JSONL, then check — are `bid`/`ask`
populated? does `exch` vary across venues? is `flag` ever non-empty? does summed
`size` reconcile against the chain endpoint's `volume` delta over the same
window? The last check reveals whether the feed is full OPRA or conflated, which
determines whether true net-premium-flow is buildable or only approximable.

#### Trade classification

Use the **plain quote rule**, not Lee-Ready. Savickas & Wilson (2003, *JFQA*),
using a proprietary CBOE dataset with true trade direction, measured on options:

| Rule | Accuracy |
|---|---|
| **Quote rule** | **83%** |
| Lee-Ready | 80% |
| Ellis-Michaely-O'Hara | 77% |
| Tick test | 59% |

The tick-test tiebreaker actively hurts in options. Dropping the ~15% of
outside-quote trades raises the quote rule above 87% — **drop them rather than
force a side**.

#### Sweep and block detection

Group child prints into a parent order:

```
same OCC symbol
AND all fills on the same side (all at/above ask, or all at/below bid)
AND timestamps within Δt of the first fill
AND ≥ N distinct exchange codes
AND Σ(price × size × 100) ≥ P_min
```

Starting parameters: `Δt = 100 ms` (500 ms loose), `N = 2` minimum / `N ≥ 3`
high-confidence, `P_min = $25k` on liquid names / `$100k` to genuinely cut noise.
Mixed-side child fills → reject the group. **Blocks** (≥500 contracts single
fill) are typically negotiated and print *between* bid and ask, so the quote rule
fails on them — classify them separately rather than forcing a side.

A trade is likely **opening** (not closing) when contract quantity exceeds the
strike's existing open interest — computable from data we already have.

#### ⚠ The spread-leg trap

OPRA trade conditions mark structure legs: `L` = leg of a spread, `M` = leg of a
straddle, `Q` = part of a combo, `P` = option leg of a buy-write; plus complex
codes `f`, `g`, `h`, `i`, `j`.

**A "$2.5M bullish call sweep" is frequently leg `L` of a spread or leg `P` of a
buy-write — one side of a structure, not a directional bet.** If Tradier's `flag`
field carries these codes, filter complex legs out and signal quality jumps
sharply. If it does not, build the detector anyway but treat its output as
low-confidence and **never let it alone flip a bias** — otherwise the engine
systematically reads institutional *hedges* as institutional *conviction*.

#### Free signals available today

Ordered by evidence strength at our 1–5 day horizon:

1. **Volume put/call ratio** — efficient predictor over **~2.5 days**; the OI
   put/call ratio predicts over **~12 days**. That is close to ideal: volume PCR
   for the holding period, OI PCR as a regime filter.
2. **Day-over-day OI delta** — OI is settled overnight by OCC, so it is the
   *authoritative* count of net new contracts per strike with **zero
   classification error**. Vol/OI says whether today's volume was new; ΔOI says
   how much stuck.
3. **Vol/OI ratio** — trivially available.
4. **Poll-sampled quote-rule tape** — each chain poll returns `last`, `bid`,
   `ask`, `last_volume` and `trade_date`; `trade_date` gives dedup so prints are
   never double-counted across polls. Honest limitation: only the most recent
   print per contract per poll is visible, so it undersamples non-uniformly.
   Scale it using the cumulative volume delta — take *direction* from sampled
   prints and *magnitude* from `Δvolume × mid × 100`. An estimator, not a
   measurement; label it as such in the UI.
5. **`bidsize`/`asksize` book imbalance** and `average_volume` normalization.

Note the literature's causal finding: options volume predicts underlying returns
mainly through **embedded leverage, not information** — informed traders use
options for leverage. That effect is captured by plain unsigned volume ratios
computable today; sweep tags are not required to harvest it.

#### Code gaps to close first

- `poller.py` **does** normalize `volume`, but `gex_snapshots` persists only
  `call_oi`/`put_oi` — **no volume columns**. Add them.
- `last_volume` and `trade_date` are **not** normalized. Add them to the
  contract normalizer.
- **IV Rank / IV Percentile is implemented nowhere in the backend** (zero grep
  hits). For a premium-selling engine this is a larger hole than order flow, and
  it makes the requirement "only sell when IVR > 40–50%" currently unenforceable.

### Dark pool — out of scope, deliberately

The requirements ask for "dark pool print concentrations". Recommendation: **do
not build this, and do not pay for it.**

Two different things get sold under one name:

- **FINRA ATS Transparency data** is weekly, *aggregated* share/trade counts per
  ATS, published 2 weeks (Tier 1) to 4 weeks (Tier 2/OTC) in arrears, with no
  prices and no timestamps. By the time it is visible, the week it describes is a
  month gone. **Useless at a 1–5 day horizon.**
- **What vendors actually sell** is consolidated-tape trades attributed to
  FINRA's TRF/ADF (exchange code `D`). That is real, near-real-time data — but
  off-exchange volume is ~45–50% of consolidated US equity volume and the large
  majority is **retail wholesaler internalization** (Citadel, Virtu, Jane
  Street filling retail marketable orders). A "dark pool print concentration"
  map is therefore substantially **a map of where retail traded** — the opposite
  of the smart money it is marketed as.

Beyond that, our instrument is *options on single names* and our edge is *where
price won't go over 1–5 days*. GEX walls already model that from a defensible
forced-flow mechanism (dealer hedging). "Big prints acted as a magnet" is
after-the-fact pattern matching.

If it is ever wanted anyway: use any stock-trades API exposing per-trade
exchange ID, filter for `D`, bucket notional by price level. No "dark pool
product" purchase is warranted.

### Short interest — free, and the one squeeze guard (deferred to v1.1)

The natural contrast with dark pool: same "positioning" theme, but this one is
**free, licensed, and has a defensible mechanism.**

| Source | Gives | Cadence | Cost |
|---|---|---|---|
| FINRA short interest | Shares short outstanding | Semi-monthly, ~2-week lag | **Free** |
| FINRA daily short sale volume | Short vs total volume per ticker | Next-day | **Free** |

```
days_to_cover = short_interest / average_daily_volume
```

**Why the lag doesn't matter here.** This is not a directional forecast — it is a
description of the **tail shape**. Short interest changes slowly, so a two-week
lag that would ruin a momentum signal barely dents a structural one.

**Why it matters to Simmer specifically.** A bear call spread is **short upside
convexity**. Shorts who cover *must buy* — forced buying stacked on top of any
rally — and days-to-cover measures how trapped they are. Two names at identical
delta, IV and wall distance are **not** the same trade if one has days-to-cover
of 10 and the other 0.5: the first has a mechanically fatter right tail, and that
tail is exactly what breaks the position.

So it enters as a **call-side veto**, never as a promoter — the same asymmetry as
sentiment.

> ⚠️ **Do not use daily short *volume* as a level.** It includes market-maker
> hedging (a MM filling your buy sells short to you, then covers), so the
> baseline routinely sits at 40–50% on liquid names. That is plumbing, not
> bearish positioning — the same misreading trap as dark pool prints. Use short
> **interest** and days-to-cover for the veto; if the daily series is used at
> all, use it as a change-versus-its-own-baseline signal per ticker.

**Priority: deferred to v1.1.** Nothing else depends on it, and it is cheap to
add once the core engine is proven.

### Vendors evaluated and rejected

| Vendor | Verdict |
|---|---|
| FlowAlgo, Cheddar Flow, BlackBoxStocks, Market Chameleon | **No usable programmatic API** — they are dashboards. Eliminated on architecture, not price. |
| Cboe All Access API | **$2,499/mo** (Tier 3), plus separate OPRA SIP subscription and professional designation. Institutional pricing. |
| Databento full OPRA | Technically excellent, but paying to ingest the entire options market to watch a dozen tickers is the wrong shape. |
| Unusual Whales | The only retail brand with a genuine documented REST API, so it wins by default rather than merit. Its sweep flags are *inferences over the same tape we can now record ourselves* — buying convenience, not unobtainable information. |

**Dark horse worth one sales email:** Cboe **Open-Close Volume Summary**
classifies every trade by participant type (customer / pro customer /
broker-dealer / market maker), action (buy/sell) **and position (open/close)**.
That is *ground truth* for the two things every flow vendor only estimates.
Drawbacks: Cboe exchanges only (~35–40% of volume, not consolidated), SFTP or
Snowflake delivery rather than REST, price not public, and the intraday dataset
changes 8 Nov 2026.

**The best-value paid purchase is probably not a flow feed at all — it is
historical options data for backtesting.** After building the free stack we will
have live signals but no way to know whether any of them work, because the
WebSocket has no replay and our recorded tape starts at zero. An unfalsifiable
signal in a live money engine is worse than no signal.

### News, sentiment, and catalysts

#### Recommended stack — free, and the constraint is licensing not rate limits

**Alpaca news (REST + WebSocket) → Gemini for scoring → cache by article id.**
Total cost **$0–2/month**. Webull fundamentals (already a dependency) covers
earnings, filings and price targets.

| Layer | Primary | Fallback |
|---|---|---|
| News (live) | **Alpaca WebSocket** `wss://stream.data.alpaca.markets/v1beta1/news` | Wire RSS firehose + regex ticker match |
| News (24h backfill) | **Alpaca REST** `/v1beta1/news` | Massive free tier (hourly) |
| Sentiment | **Gemini** (structured output) | Massive `insights[].sentiment` as slow cross-check |
| Earnings / filings / price targets | **Webull fundamentals** | SEC EDGAR (free) |
| Macro | Hardcoded FOMC/CPI table | FRED |

**Alpaca is the find.** Benzinga-sourced, **free with a paper account** (email
signup, no funding), REST *and* WebSocket, **200 calls/min** on the free tier,
full article body via `include_content`, history back to 2015, params
`symbols/start/end/sort/limit/exclude_contentless`. It is push-based, so it is as
fast as paying Benzinga directly — Benzinga's own API is sales-gated well above
their $197/mo terminal and buys only server-side filtering and replay, which are
irrelevant at 20 tickers.

**Wire RSS is the free fallback and the fastest source that exists** — it *is* the
origin, ahead of every aggregator. `https://www.prnewswire.com/rss/news-releases-list.rss`
is verified working (RSS 2.0, ~26 items/3.5h), with tickers inline in the text
(`(NASDAQ: WIX)`) requiring regex extraction rather than a structured symbol
field. It covers exactly the binary-catalyst category.

#### Providers ruled out — and why it's licensing, not limits

| Provider | Verdict |
|---|---|
| **Finnhub `/company-news`** | Technically ideal (free, 60/min, `from`/`to`, full fields, 1yr history) but **legally disqualifying**: ToS restricts plans to *personal use*, bars business use "even internally without written approval", and bars redistributing "data **or derived results from the data**" — which covers publishing even our own sentiment score |
| **Alpha Vantage `NEWS_SENTIMENT`** | Fails twice: **25 req/day = one snapshot per ticker per day**, not 5-minute polling (that needs ~5,760/day → $49.99/mo floor); and ToS grants only personal, non-commercial use. Its score bands also compress to ~±0.4 — weak dynamic range |
| **TradingView** | **Hard no.** ToS: *"we do not permit commercial usage of any of our services or APIs"*, plus a non-display ban covering algorithmic decision-making and a redistribution ban, with named audit/termination rights. Every "TradingView news API" is a scraper on undocumented internals |
| Massive (ex-Polygon) | Free tier includes news + pre-computed sentiment, but **updated hourly** — useless for velocity |
| NewsAPI.org / NewsData.io | 24h and 12h delays respectively |
| Marketaux free | 3 articles per request |
| Tiingo $30/$50 | "Internal Use Only", and no sentiment field |
| yfinance / `api.nasdaq.com` | Unofficial/undocumented, personal-use-only, 429s under load — prototype only |

> **The architectural rule that keeps this clean:** store and display **only our
> own derived outputs** (score, velocity flag, catalyst boolean) plus headline
> text with a clickthrough to the publisher URL. **Do not re-host article
> bodies.** If Simmer becomes a sold multi-user product displaying headlines,
> confirm terms with Alpaca or move to their Broker API.

#### Webull news does not exist — but its fundamentals do

Verified three ways (API reference has only Market Data / Trading / Connect /
Broker; all 59 SDK request classes, zero match "news"; changelog never lists
one). **However**, Webull's 2026-06-27 Fundamentals release covers much of the
catalyst layer, already per-user authenticated in our codebase:

| Request class | Covers |
|---|---|
| `get_earnings_calendar_request.py` | Earnings dates |
| `get_sec_filings_request.py` | Filings |
| `get_analyst_rating_request.py`, `get_analyst_target_price_request.py` | **The "latest price targets" requirement** |
| `get_corp_action_request.py`, `get_dividend_calendar_request.py` | Ex-dividend dates → the early-assignment check |
| `get_capital_flow_request.py`, `get_noii_*` | Order-flow / imbalance inputs |

⚠️ Response shapes are **unverified** (docs 404 without auth) — in particular
whether earnings rows carry confirmed-vs-estimated and BMO/AMC. Verify
empirically before trusting it as the primary catalyst source; keep SEC EDGAR as
ground truth either way.

⚠️ **Also check the SDK pin.** `webull-inc/openapi-python-sdk` was
**archived 2026-06-22**; the live repo is `webull-inc/webull-openapi-python-sdk`.
Confirm which our `webull-openapi-python-sdk>=2.0` dependency resolves to.

#### FinBERT — excluded, and the obvious workaround does not work

`ProsusAI/finbert` has **no license field at all** (confirmed via the HF API).
The GitHub repo's Apache-2.0 covers the *code*; nothing addresses the weights.
The fine-tuning corpus, Financial PhraseBank, is **CC BY-NC-SA 3.0** and
commercial use requires contacting the authors. Whether the NC restriction is
transitive to fine-tuned weights is **genuinely unsettled — no controlling case
law either way.** That is a risk to accept, not a question with an answer.

**The `distilroberta` swap does not fix it.** `mrm8488/distilroberta-finetuned-
financial-news-sentiment-analysis` declares apache-2.0 but was fine-tuned on *the
same* Financial PhraseBank. An uploader's tag does not cure upstream provenance;
it only changes who is making the claim. Its reported 0.98 accuracy is on its own
split of a 4,840-sentence set — not comparable to real headline accuracy.

**Verdict: do not put PhraseBank-derived weights in a sold product.** Use Gemini,
which has clean commercial terms and makes the question disappear. FinBERT also
scores *sentences, not entities* — it cannot tell that "JPMorgan raises price
target on Goldman Sachs" is positive for GS and neutral for JPM.

#### Gemini configuration — the settings matter more than the model

- **Model:** `gemini-3.5-flash-lite`, `thinking_level: "minimal"`. Google's own
  docs say to use minimal thinking for classification. `gemini-2.5-flash-lite`
  is the alternative if thinking genuinely **off** is wanted (the only model in
  the lineup with that default) plus ~0.29 s TTFT.
- **Cost trap:** avoid `gemini-3.7-flash` at default `medium` thinking. Thinking
  tokens bill at the **output** rate and you are charged for reasoning you never
  see — that alone is the difference between ~$0.30/mo and ~$8/mo, and 3.7's
  promotional pricing **doubles on 1 Jan 2027**.
- **Structured output:** number schemas support `minimum`/`maximum`, so pin the
  score to `{"type":"number","minimum":-1.0,"maximum":1.0}` with a string `enum`
  reason code. Google explicitly warns about "schema-compliant but semantically
  incorrect outputs" — **clamp and validate server-side anyway**.
- **Determinism is best-effort, not contractual.** `seed` and `temperature: 0`
  exist but Google documents them as best-effort, with reproduced counter-examples.
  **Cache scores by article id / headline hash** — the only real reproducibility
  guarantee, it makes backtests stable, and it collapses API volume since the same
  wire story appears across many sources.
- **⚠️ Score only NEW headlines.** With 288 polls/day, re-scoring the whole 24h
  window every poll costs **~100× more for identical output**. The cache is a
  correctness *and* cost mechanism.

**Measured cost at 20 tickers, 5-min polling, ~500 new headlines/day** (batched
25 per call → ~20 calls/day):

| Model | Monthly |
|---|---|
| `gemini-2.5-flash-lite` ($0.10/$0.40 per M) | **~$0.22** |
| `gemini-3.7-flash` (promo $0.75/$3.75 through 31 Dec 2026) | ~$1.92 |
- Note the API is migrating to the **Interactions API**; `generateContent` still
  works but the two have different parameter shapes for structured output and
  thinking. Pick one and don't mix.

Log the provider score alongside our own from day one. There is no ground truth
here and nobody has one — after ~4–6 weeks, hand-label a few hundred headlines
where the sources disagree and that becomes a Simmer-specific validation set
worth more than any published benchmark.

#### Deduplication is not hygiene — it is where the signal lives

Boudoukh, Feldman, Kogan & Richardson (NBER w18725) found that on **identified,
firm-specific** news days return variance is **120% above** no-news days, while
on *unidentified* news days it is only **20% above**. Raw headline volume buys a
20% variance bump; correctly classified, deduped, firm-specific news buys 120%.

One press release becomes a dozen wire copies within 90 seconds. Undeduped, the
velocity detector measures **syndication breadth, not novelty**.

Recommended approach: normalize the headline (lowercase, strip punctuation,
ticker tags, source suffix), take token 3-shingles, and collapse into a cluster
at **Jaccard ≥ 0.70 within a 6-hour window**. Count **clusters**, not articles —
but keep cluster size as a separate `breadth` feature. A 6-cluster burst where
each cluster has size 1 (six outlets writing distinct stories) is a far stronger
volatility signal than six syndicated one-offs.

#### News velocity — the algorithm

The naive approach (z-score on headline counts per hour) fails three ways:
overdispersion from syndication clustering makes thresholds far too tight;
intraday seasonality makes it fire every morning at 08:30 ET; and at a base rate
of ~2 articles/day a 5-minute bucket has μ ≈ 0.007, where *any* nonzero count is
a >10σ "event".

**Statistic: negative-binomial upper-tail p-value on deduped cluster counts over
a 60-minute rolling window, against a seasonally-matched, empirical-Bayes-shrunk
baseline.**

| Constant | Value | Why |
|---|---|---|
| `WINDOW` | 60 min (12 buckets), rolling every 5 min | Gets expected counts into a range where a count test is meaningful |
| `LOOKBACK_DAYS` | 20 trading days | Baseline depth |
| `GUARD_BUCKETS` | 6 (30 min) | EARS-C2-style guard band, so a burst that began 20 min ago cannot inflate its own baseline |
| `DEDUP_JACCARD` | 0.70, 6h window | See above |
| `MIN_CLUSTERS` | 3 | **Hard gate** — stops the one-article-is-infinity-sigma failure |
| `ALERT_P` | 0.001 | ≈1 false alert per ticker per 13 days; ~4/day across a 50-ticker list |
| `WARN_P` | 0.01 | Softer "elevated" tier |

Three design choices carry the weight:

- **Seasonally-matched baseline, not a trailing mean.** Baseline for the current
  window = counts in the *same bucket-of-day* on the previous 20 trading days.
  This deseasonalizes by construction — no STL, no harmonics — and is immune to
  the 08:30 spike. Pool the intraday shape across all tickers (it is a
  market-wide property, not a ticker property).
- **Negative binomial, not Poisson.** Poisson forces Var = Mean; news violates
  this structurally because one event generates a *correlated cluster* of
  articles. Expect dispersion φ ≈ 3–10 on 5-min buckets — **measure it on our own
  feed before trusting any threshold.** Using Gamma-Poisson (empirical Bayes)
  gives the NB predictive distribution for free.
- **Empirical-Bayes shrinkage across tickers.** Fit a Gamma prior to the
  cross-sectional distribution of per-ticker rates; sparse tickers get pulled
  toward the pooled rate, dense ones barely move. This also removes the
  cold-start problem entirely — a brand-new ticker starts at the pooled rate.

Report an **exact NB tail probability, not a z-score**: a p-value is directly
comparable between a 2-article/day small-cap and a 50-article/day mega-cap; a
z-score is not. Apply hysteresis — a burst stays "on" until p > 0.05 for 3
consecutive polls.

*Kleinberg's burst automaton is the canonical method but is a batch/offline
optimizer; use it for backtest labelling, not the 5-minute loop. Twitter's
S-H-ESD is unusable here because MAD is frequently exactly 0 on integer counts of
0–3.*

#### Sentiment persistence — asymmetric, and this is the key finding

Heston & Sinha (2017, *Financial Analysts Journal* 73(3); Fed working paper
FEDS 2016-048), >900,000 stories, found:

- **Daily news predicts returns for only 1–2 days. Weekly-aggregated news
  predicts for one quarter** — up to 13 weeks, even for stocks with a single news
  event per week. *Aggregation is what converts a 2-day signal into a 13-week
  one.*
- **Positive sentiment decays fast:** coefficient +0.0304 (t=27.6) at week 0,
  +0.0017 at week 1, +0.0008 at week 2, ~0 by week 3. Half-life ≈ 1 week.
- **Negative sentiment persists:** −0.0329 at week 0 and still statistically
  significant at **week 13**. Half-life on the order of 6–10 weeks. "Bad news
  travels slowly."
- Week-0 long-short return is 3.4–4.2%, then collapses ~95% to a small, nearly
  *constant* drift — not exponential decay, a large jump plus a flat tail.
- **The delayed response is realized at the next earnings announcement**, not
  smoothly: the pre-earnings 13-week cumulative abnormal return is only 0.25%.

Tetlock (2007, *JF* 62(3)) shows the *index-level* picture is different again:
1-sd pessimism → −8.1 bp next day, reversed +6.8 bp over days 2–5, with the
5-lag sum statistically indistinguishable from zero. **At index level, sentiment
is a ~1-day impulse with near-complete reversal inside a week.**

Implementation:

```python
HALFLIFE_POS = 5    # trading days (~1 week; dead by week 3)
HALFLIFE_NEG = 35   # trading days (~7 weeks; significant at week 13)

def persistence(s: float, h: float) -> float:
    """Will this sentiment still hold at horizon h (trading days)?"""
    hl = HALFLIFE_NEG if s < 0 else HALFLIFE_POS
    w = 0.5 ** (h / hl)
    if h < 1:
        w *= 0.25   # day-0 move is mostly contemporaneous impact + reversal,
                    # not predictive — discount hard
    return w
```

Feed it **sentiment averaged over a trailing 5 trading days**, not a single
day — this is the single most evidence-backed design choice available.

Three mandatory caveats:

1. **Gate `HALFLIFE_NEG` on earnings.** Because negative-sentiment persistence
   is realized *at* the next earnings announcement, if the spread expires before
   that date the long half-life is largely unrealizable — fall back to the short
   half-life. Treat this as required, not optional.
2. **Do not apply this to index underlyings.** For SPX/DJX use a ~1-day
   half-life with an explicit sign flip on days 2–5.
3. **Do not apply this intraday.** Sub-daily the empirical shape is
   impulse-then-reversal; a monotone decay would hold a signal that has already
   inverted.

The 5- and 35-day half-lives are fits to published coefficient decay, not
numbers any paper states — the coefficients are real, the exponential
parameterization is an approximation.

#### The asymmetry's consequence for Simmer

Positive news: the volatility we sell into resolves fast, and the directional
signal is gone within about three weeks. Negative news: the vol resolves fast
*but the directional tail risk does not*. That argues for **treating bull put
spreads and bear call spreads asymmetrically after bad news** — a put spread sold
under fresh negative sentiment carries persistent drift against it that a call
spread sold under fresh positive sentiment does not.

#### Unclosed evidence gap

No study was found directly validating that abnormal news *volume* predicts
*implied* volatility expansion — which is precisely the question a premium seller
cares about. **Treat it as untested and measure it on our own data** rather than
assuming it. This is the most valuable gap to close before weighting velocity
heavily in the composite.

### Catalyst detection — the hard gate

This is the input that **vetoes**, and the one the product's safety rests on.
Selling a credit spread through an unpriced binary event is the fastest way to
lose more than the position was ever going to earn.

#### SEC EDGAR — free, official, and the highest-leverage piece here

The `getcurrent` Atom feed spells out 8-K **Item numbers in plain English in the
`<summary>`**, so no document parsing is needed:

```
GET https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&output=atom&count=40
```

```xml
<summary type="html"><b>Filed:</b> 2026-08-14 <b>AccNo:</b> 0001104659-26-097364
<br>Item 2.02: Results of Operations and Financial Condition
<br>Item 9.01: Financial Statements and Exhibits</summary>
```

`data.sec.gov/submissions/CIK##########.json` is documented by the SEC as having
**sub-second processing delay** and exposes a columnar `filings.recent` with an
`items` array. Full-text search (`efts.sec.gov`) lags by hours — backfill only,
never live alerting.

**⚠️ Key on `acceptanceDateTime`, not `filingDate`.** After-hours 8-Ks carry the
*next* business day's date. The 17:25–17:30 ET cluster is exactly the earnings
8-K wave that gaps the underlying at tomorrow's open — keying on `filingDate`
misses precisely the filings that matter most.

> **⚠️⚠️ And `acceptanceDateTime` lies about its timezone.** `data.sec.gov`
> appends a `Z` to the value, but the timestamp is **Eastern, not UTC**. Parsing
> it as UTC shifts a 17:32 ET earnings 8-K to 13:32 ET — reclassifying an
> after-hours gap-maker as a harmless mid-session filing, which is precisely the
> failure this gate exists to prevent. Strip the `Z` and tag ET; honour a real
> numeric offset when one is present (the Atom feed does send one). Found by a
> failing test during implementation, not by reading the docs.

> **Implementation note:** `Database.connect()` runs migrations while holding the
> non-reentrant `_lock`, so any persistence helper must resolve the connection
> *before* taking that lock or it self-deadlocks.

Hard-block list (block outright, don't merely down-weight):

| Item / form | Meaning | Why |
|---|---|---|
| **4.02** | Non-reliance on prior financials (restatement) | Extreme; −20%+ gaps |
| **1.03** | Bankruptcy or receivership | Extreme |
| **3.01** | Delisting notice / listing-rule failure | Extreme |
| **4.01** | Change of certifying accountant | Auditor resignation |
| **NT 10-K / NT 10-Q** | Late-filing notification | **Severely underrated** — often precedes a 4.02 restatement or 3.01 delisting |
| **424B5 / 424B4** | Priced offering / shelf takedown | Files after hours, gaps small caps overnight |

Elevated-risk (down-weight, not necessarily block): `1.01`/`1.02` (material
agreement), `2.01` (completed acquisition), `2.05`/`2.06` (impairment), `5.02`
(officer departure), `7.01` (Reg FD — often guidance), `8.01` (catch-all, where
biotech readouts and legal outcomes land), `SC 13D` (activist stake; `SC 13G` is
passive and mostly noise), `SC TO-T`/`SC 14D9` (tender offer), `PREM14A`/
`DEFM14A` (merger proxy).

**Item 2.02 is ground truth that earnings actually happened** — use it to repair
vendor calendar dates. If a 2.02 lands for a ticker whose calendar didn't predict
it, that vendor just lost a reliability point for that name.

Compliance: ≤10 req/s, declare `User-Agent: EdgeLane <email>` and
`Accept-Encoding: gzip`. **`data.sec.gov` does not support CORS**, so this must
live in the backend. Map CIK→ticker via the cached
`https://www.sec.gov/files/company_tickers.json` (10,391 entries; `cik_str` is an
int and must be zero-padded to 10 digits).

#### Earnings dates

The number to internalize: **~35–45% of forward earnings dates in any calendar
are model estimates, not company-announced facts.** Wall Street Horizon has
published seasons where only 55% and 62% of their universe had *confirmed*. Cheap
vendors do not tell you which is which.

| Source | Confirmed flag? | Time of day? | Verdict |
|---|---|---|---|
| **Benzinga via Massive** (`/benzinga/v1/earnings`) | ✅ `date_status` = `confirmed`\|`projected` | ✅ exact HH:MM:SS EST | **Best value.** $99/mo partner add-on |
| Nasdaq `api.nasdaq.com/api/calendar/earnings` | ❌ | ✅ `time-pre-market`/`time-after-hours`/`time-not-supplied` | **Free, unauthenticated**, but undocumented internal endpoint — no SLA, ToS risk. Cross-check, not a dependency |
| FMP `earning-calendar-confirmed` | ✅ | ❌ | Stuck on the **legacy v4 path**, never migrated to `/stable` — deprecation risk |
| Finnhub `/calendar/earnings` | ❌ | ✅ `bmo`/`amc`/`dmh` | Documented history of *not correcting* stale dates. Not alone |
| Alpha Vantage `EARNINGS_CALENDAR` | ❌ | ❌ | 12-month horizon is its one advantage — coarse screening only |
| Wall Street Horizon / TMX | ✅ gold standard | ✅ | Five figures/yr. Out of reach |

> **Tradier is not a catalyst source.** Its `/markets/calendar` is market
> open/close/holidays. The corporate-events endpoint exists only on the old
> portal under `/beta/` and has been in beta since **October 2014** — twelve
> years, and it isn't listed in the current Market Data docs at all.

**Design rule: no cheap source is trustworthy alone.** Cross-check ≥2 sources;
when they disagree on the date, or when the date is unconfirmed, **block the
entire week** rather than trying to be precise. An unconfirmed earnings date is a
*distribution*, not a date.

#### Macro calendar — a hardcoded table is the correct choice

A deliberate decision, not laziness:

- **No free machine-readable source exists.** The Fed publishes **no ICS, no
  JSON, no feed** (verified — the FOMC calendar page contains zero feed links).
  BLS **actively 403s scripted requests** to `bls.gov` under an explicit anti-bot
  policy; `api.bls.gov` works but serves *data, not the release schedule*.
- **Forward visibility is enormous** — as of July 2026 the Fed had already
  published all eight 2027 meetings plus January 2028.
- **The dates essentially never move.**

So: `market/backend/app/macro_calendar.json` with `{date, time_et, event,
severity, confirmed, source}` for FOMC (plus `sep: true` on dot-plot meetings —
the higher-vol ones), CPI, PPI, NFP and PCE, plus **`valid_through`** and
**`confirmed_through`**.

**As built: 113 rows, `valid_through` 2027-12-31, `confirmed_through`
2026-12-23.** Verified against primary sources: all FOMC 2026+2027 with SEP
flags (federalreserve.gov), and CPI/PPI/NFP for all of 2026 (bls.gov 403s
scripted requests, but reads cleanly through a text-extraction proxy) plus
PCE Aug–Dec 2026 (bea.gov).

**55 rows are derived, not verified** — all 2027 CPI/PPI/NFP/PCE, because BLS's
calendar index stops at December 2026 and BEA's 2027 query returns 2026 rows;
neither agency had published 2027 yet. Each derived row records its rule and an
`uncertainty_days`, backtested against 2026 actuals:

| Series | Derivation | Backtest | `uncertainty_days` |
|---|---|---|---|
| CPI | 8th business day | 6/12 exact, all within 2 days | 3 |
| PPI | CPI + 1 business day | — | 3 |
| NFP | First Friday (second when the 1st is a Friday) | all 12 of 2026 correct | 2 |
| PCE | Business day nearest the 27th | 2026 spanned the 23rd–30th | 5 |

**A derived date blocks a *range*, not a day** — unconfirmed rows expand to
`date ± uncertainty_days`. Same principle as unconfirmed earnings: an
unverified date is a distribution.

> Worth knowing when reading the 2026 rows: **NFP Feb 11 is not a Friday**, and
> PPI lands Jan 30 / Feb 27 / Mar 18. Those are 2025-shutdown backlog artifacts,
> verified — not derivation errors. Don't "fix" them.

**Refresh path:** BLS and BEA publish the following year in autumn. Replace the
derived rows and bump `confirmed_through` then — roughly 15 minutes once a year.

**The failure mode is asymmetric, so bound it.** A stale table fails *open* —
you'd hold a spread through a CPI print. Add a startup assertion that
`valid_through` is ≥90 days out, and **refuse to score any candidate whose expiry
falls beyond the table's last date**, logging loudly. One assertion turns a
silent wrong answer into a visible refusal.

FRED (free key) is optional belt-and-braces — but its `releases/dates` endpoint
defaults the realtime window to *today*, which **excludes future dates**. Set
`realtime_end` far out and pass `include_release_dates_with_no_data=true`, and
enumerate `fred/releases` once to record real release IDs rather than guessing.

*Avoid: Trading Economics' `guest:guest` key is discontinued (every tutorial
recommending it is stale); Finnhub's economic calendar is premium/enterprise;
ForexFactory's unofficial JSON works and carries an `impact` rating but is
one-week-forward and unlicensed.*

## The watcher loop

`simmer_watcher.py`, started from the existing `lifespan` in `main.py` as a
third task alongside `poll_task` and `eval_task`:

```python
simmer_task = asyncio.create_task(simmer_loop(client, db, runtime_settings),
                                  name="edgelane.simmer_loop")
app.state.simmer_task = simmer_task
```

Shape follows `poller.py` exactly:

- A module-level `state = SimmerState()` singleton holding `latest_by_key`
  (keyed `symbol|expiration`), `last_sweep_at`, `last_error`, `is_running`,
  `watched_count`. Routes import it directly.
- `try: while True:` with inner `except asyncio.CancelledError: raise` and
  `except Exception: log.exception(...); await asyncio.sleep(10)`.
- Per-symbol failures are swallowed and recorded — one bad ticker never kills
  the sweep.
- All DuckDB writes via `await asyncio.to_thread(...)`.

### Cadence and cost control

The requirement is a 5-minute sweep. Not every input needs that cadence, and
some are expensive:

| Input | Cadence | Rationale |
|---|---|---|
| Quote + chain (Tradier) | 5 min | Cheap, drives everything structural |
| GEX/DEX walls, expected move, skew | 5 min | Pure math over the chain already fetched |
| IV rank | Once daily (at close) | It's a *rank over daily history*; intraday recompute is meaningless |
| News fetch | 15 min | Headlines don't arrive faster than this in practice |
| Gemini sentiment scoring | On new headlines only | Deduped by `headline_hash` — never re-score a seen headline |
| Catalyst calendar | Once daily + on watchlist add | Earnings dates move rarely |

Sweeps run only during market hours plus a pre-market window, reusing
`poller._is_market_open()`. Outside those, the loop idles like the existing
poller does.

**Union-of-watchlists model:** the loop fetches the distinct set of
`(symbol, expiration)` across *all* users' active watchlists, computes each once,
and stores one readiness row. Per-user thresholds are applied at **read/alert
time**, not compute time. Twenty users watching NVDA cost one computation.

### Computation reuse — the two-tier cache

Research is expensive (external API calls, LLM scoring, EDGAR polling). Scoring
is cheap (pure math over a chain already in hand). So they cache differently, and
conflating them is the main way this design goes wrong.

| Tier | Key | Holds | Lifetime |
|---|---|---|---|
| **1 — Research** | `symbol` | News + scored sentiment, velocity state, catalyst flags, earnings/ex-div dates, IV rank/percentile, Yang-Zhang RV, flow aggregates (Vol/OI, ΔOI, PCR) | **Per-field TTL, up to 24 h** |
| **2 — Readiness** | `(symbol, expiration)` | Composite score, gate results, suggested structure/strikes/credit, POP, EV, Alpha | **Recomputed every sweep — never cached across sweeps** |

This gives exactly the behaviour wanted: a second user adding the same ticker
**and** the same expiry reads a readiness row computed seconds ago and costs
nothing. A user adding the *same ticker, different expiry* creates a **new tier-2
record** but reuses the entire tier-1 research block — no re-fetching news, no
re-scoring headlines through Gemini, no second EDGAR sweep, no repeat earnings
lookup.

> **Never let a 24-hour TTL reach the score.** The chain moves continuously; a
> cached "ready" would tell a second user to sell a spread whose credit has since
> collapsed. Tier 2 is always fresh math over fresh quotes. Tier 1 is what gets
> amortised.

#### Per-field TTLs

A single 24-hour TTL across the board would be wrong in both directions — too
long for some fields, pointlessly short for others.

| Field | TTL | Why |
|---|---|---|
| Quote / chain / greeks | **Sweep only (5 min)** | Drives credit and fill; the one thing that must never be stale |
| GEX / DEX walls, expected move, skew | Sweep only | Pure math over the chain — cheaper to recompute than to cache |
| Headline sentiment, keyed by article id | **Permanent** | The same wire story never needs re-scoring; this is also the main Gemini cost control |
| Aggregate ticker sentiment + velocity | **15 min** | Matches the news poll cadence |
| Catalyst flags (8-K, earnings, ex-div) | **24 h** — but see invalidation below | Calendar data moves rarely |
| IV rank / IV percentile | **Until next close** | It is a rank over *daily* history; intraday recompute is meaningless |
| Yang-Zhang RV | Until next close | Daily OHLC input |
| Flow aggregates (Vol/OI, ΔOI, PCR) | Sweep for Vol/OI; **daily** for ΔOI | OI settles overnight at OCC |

#### Mandatory invalidation

TTL expiry is not the only trigger. A stale "no catalyst" is precisely the
dangerous value, so tier-1 research is **invalidated immediately, regardless of
age**, when any of these fire:

- A hard-block SEC filing lands for that symbol (8-K item 1.03/3.01/4.01/4.02,
  NT 10-K/Q, 424B4/B5)
- A news-velocity burst crosses `ALERT_P`
- An earnings date for that symbol changes, or a two-source cross-check starts
  disagreeing
- The symbol's chain fails a sanity check (crossed/locked, missing greeks)

#### Why cross-user sharing is safe here

Worth stating explicitly, because everything else in the system is strictly
user-isolated: **tier-1 research and tier-2 readiness are market data, not user
data.** They contain no user identifier and are derived entirely from public
sources. They therefore live in **DuckDB (backend-only)**, while
`simmer_watchlist`, `simmer_alerts` and `simmer_settings` stay in **Supabase
under owner-scoped RLS**. The only user-specific step is applying that user's
thresholds at read time. Nothing about which tickers a given user watches is
inferable from the shared cache.

#### What this is worth

At 20 users with realistic watchlist overlap on liquid names, the external call
volume — Alpaca, Gemini, EDGAR, earnings calendar — drops by roughly an order of
magnitude versus computing per user. It also makes the product's marginal cost
per additional user close to zero for any ticker already being watched, which is
what makes a free tier viable later.

*(Note: dark-pool and block-print work is currently out of scope — see
[Data sourcing](#dark-pool--out-of-scope-deliberately). If it is ever added, it
belongs in tier 1 on a daily TTL, since the underlying FINRA data is published in
arrears anyway.)*

## Alerts

State machine per `(user, symbol, expiration)`:

```
cold ──score ≥ user.min_score AND no veto──▶ ready ──score < min_score − hysteresis──▶ cooling ──▶ cold
  ▲                                            │
  └──────────────any hard gate trips───────────┴──▶ vetoed
```

- **Hysteresis is mandatory.** Without it a score oscillating around the
  threshold emits an alert every 5 minutes. Require the score to fall a margin
  below the trigger before re-arming, plus a minimum dwell time in `ready`.
- **Fire once per transition**, not per sweep.
- Delivery: in-app feed always (`simmer_alerts` table, which the UI polls);
  email optional via the existing `emailer.send_email()`.
- Every alert row stores the **full component breakdown** in `payload` so the UI
  can show *why* it fired without recomputing, and so post-hoc calibration can
  ask which components actually predicted outcomes.

### Exit alert — when a fired pick *loses* ready (`state="exit"`)

A `ready` alert is a snapshot at fire time; the position it named can deteriorate
while the alert sits in the feed. So a fired pick that **loses ready is replaced
by an `exit` alert** (`fanout_exit_alert` in `simmer_watcher.py`), for every user
holding the `ready` row — **acknowledged or not** — marking the stale one replaced and
inserting a red `exit` carrying a from→to `payload.exit.reason`. It fires when:

- the decision drops and the score falls below `ready − exit_margin` (the same
  hysteresis band as re-arming, so a dip *inside* the band does **not** fire); or
- the engine is **vetoed** (no tradable structure); or
- the direction **reverses** — `bull_put ↔ bear_call` (`_STRUCT_DIR` sign flip).
  A same-side re-pick that keeps you tradable (e.g. `bull_put → iron_condor`,
  neutral) is **not** an exit — nagging a close there is a false positive.

No `min_score` gate (an exit is about a position already held, not a new entry). A
genuine re-entry later supersedes the exit: `fanout_alert` replaces any open `exit`
before inserting a fresh `ready`, and `_has_open_alert` is scoped to `state=ready`
so an open exit never blocks the re-entry.

### Erosion chip — a live indicator, **not** an alert (`payload.erosion`)

Each sweep, `update_erosion_chips` reprices every open `ready`/`exit` alert's **own
frozen legs** against the live book (reusing `simmer_engine._package_quote`) and
stamps `payload.erosion` — read by the UI as a bracketed word on the alert row,
with detail in the click-through modal. It is enrichment only: **no new row, no
beep**, and the payload is written **only when the level changes** (bounded to a
handful of writes/day). Levels:

- `eroding` — cost-to-close has stayed ≥ `erosion_warn_ratio ×` the entry credit
  for a **sustained** `erosion_window_sec` (~10 min), and **self-clears** the
  moment it recovers below `erosion_clear_ratio ×`. Never sticky. The confirm
  clock (`state.erosion_by_alert[id].since`) starts at the warn crossing, keeps
  running between clear and warn, and resets below clear. Seeded from the stored
  payload on first pass so a chip can't stick stale across a backend restart.
- `deep_itm` — the short strike is breached right now; shown immediately,
  independent of the window (a position fact, not a trend).

Thresholds live in the DB-overridable `readiness_drift` config section
(`exit_margin`, `erosion_window_sec`, `erosion_warn_ratio`, `erosion_clear_ratio`);
code defaults need a backend restart. Both passes run **market-hours only** (they
ride inside `process_alerts`), since repricing off dead after-hours quotes is noise.

## Gap analysis and open risks

### Corrections to widely-repeated rules

These are load-bearing. Each one, implemented the common way, produces a wrong
engine:

| # | Common rule | Correct |
|---|---|---|
| 1 | POT ≈ 2 × delta | **POT ≈ 2 × N(−d2)** — the folk rule understates touch risk 5–45% |
| 2 | `EV = POP×credit − (1−POP)×maxloss` | Structurally biased negative — **integrate the payoff** |
| 3 | "The engine has positive EV" | **Risk-neutral EV is exactly zero** — all edge is IV vs realized vol |
| 4 | "Collect ⅓ width at 16 delta" | **Mathematically impossible.** Max C/W = P(short ITM) |
| 5 | `EM = straddle × 0.85` | `1 SD = 1.2533 × straddle`; straddle/S is the **MAD**, ~20% below 1 SD |
| 6 | "45 DTE is the theta sweet spot" | **Θ/Γ is constant across DTE** — the rationale is false (the rule still works, for a different reason) |
| 7 | Garman-Klass / Parkinson for RV | **~23% biased low** with overnight gaps → universal VRP false positives. Use Yang-Zhang |
| 8 | "IV − HV > 5 vol points" | VRP gates must be **ratios** |
| 9 | "Sell 5–10 delta, it's safer" | **Negative-EV.** Optimum is 0.25–0.30 |
| 10 | "Steep put skew = more premium" | True for naked puts; **backwards for put credit spreads** |

### Blocking — resolve before or during Phase 1

**1. Cross-origin SSO needs a decision.** Ambient SSO between two `*.vercel.app`
origins is impossible (Public Suffix List). Either buy a domain (~$15/yr,
transparent) or build the opaque-ticket hand-off. **Build the ticket now
regardless** — it works today and survives the later domain move.

**2. Matrix's per-tab session model conflicts with SSO.** `sessionStorage` gives
per-tab multi-user isolation; a shared cookie destroys it. Mutually exclusive.
Decide in the same PR that ships SSO.

**3. The options tape has no history and accrues only forward.** Tradier's
WebSocket offers no replay. **Start the recorder in Phase 0, before any consumer
exists.** Every day of delay is unrecoverable data.

**4. Tradier permits one streaming session at a time.** Nothing uses the
WebSocket today, so no conflict now — but it is a hard ceiling. The recorder must
be a single shared process on the house account feeding all users, never
per-user streams.

> **Resolved:** the IV-history bootstrap, which looked like a hard blocker, is
> solved by the **cross-sectional VRP percentile** — ranking `IV30/RV20` across
> the watchlist needs zero history and performs on par with 252-day IVR. Ship
> that on day one and blend in the time-series signal as history accrues.

### Significant — plan for, don't block on

**5. No LLM client exists on the backend.** Zero references in
`market/backend/app/`. `httpx` is already a dependency, but client, retry,
schema validation and caching are net-new.

**6. Signals will be live but unfalsifiable.** After Phase 1 there will be flow
and sentiment signals with **no way to know whether they work.** The
highest-value purchase is therefore *historical options data for backtesting* —
not a real-time flow feed. It also backfills IV history, solving two problems
with one spend.

**7. Composite weights barely matter; signal quality dominates.** Simulated
selection showed <0.1pp difference between arithmetic, geometric and hard-gated
scoring forms, versus a 2–5pp gap to the oracle. **Do not spend effort tuning
weights. Spend it on estimating VRP and liquidity accurately.**

**8. Two requirement claims are unvalidated by any literature found:** that
abnormal news *volume* predicts *implied* volatility expansion, and that the
weights are correct. Both testable on our own data via `simmer_outcomes`.

**9. Sandbox cannot exercise the tape** (15-min delayed, no tick data). The
WebSocket path can only be developed against production — use a read-only
production credential and keep the recorder strictly separate from order paths.

**10. Feed quality is unverified.** Whether Tradier's option `timesale` is full
OPRA, and whether `flag` carries OPRA condition codes, are unknown. **Run the
reconciliation test during market hours before building the sweep detector.** If
`flag` is empty, spread legs can't be filtered and sweep output stays
low-confidence.

**11. Deployment details that break silently:** `sync_supabase_site_url()`
rewrites the redirect allow-list from `$VERCEL_PROJECT` on **every** deploy, so
with two Vercel apps each deploy can clobber the other's allow-list — it must
emit both origins, not just the one being deployed. Turnstile needs the new
hostname (else error 110200).

*(CORS is no longer on this list — `edgelane-simmer` was chosen precisely so it
matches the existing regex.)*

**12. No frontend reads `tools_enabled`** — needed for a proper "not enabled"
screen instead of a bare 403.

**13. Simmer fishes in the weaker pool.** Index VRP exceeds single-name VRP
because of the embedded correlation risk premium. Targeting single names is a
product decision, but it means leaning harder on structural gates to compensate —
and being honest with the user about it.

### Unresolved practitioner disagreements — make configurable, log outcomes

IVR threshold 30 vs 50 · IVR vs IVP primacy · IV-vs-own-history vs
IV-vs-forecast-RV as the gate (Sinclair/ORATS take the latter) · whether stop
losses help or hurt short premium (our simulation says help, contradicting common
claims) · whether steep skew is opportunity or warning · selling into earnings.

Where practitioners split, the engine should expose the knob and record the
outcome. That signal→outcome table is what turns Simmer from a toy into something
validatable.

### Resolved — news sourcing

- **Can v1 ship free? Yes** — Alpaca (Benzinga-sourced, free paper account,
  200 calls/min, REST + WebSocket) plus Gemini at $0–2/month. **The binding
  constraint turned out to be licensing, not rate limits.**
- **Finnhub and Alpha Vantage free tiers are unusable in a sold product** —
  both restrict to personal, non-commercial use, and Finnhub explicitly extends
  that to *derived results*, i.e. our own sentiment score.
- **TradingView is off the table** — ToS bans commercial API usage,
  non-display/algorithmic use and redistribution, with named enforcement rights.
- **Webull has no news endpoint**, but its Fundamentals release covers earnings,
  filings, dividends and **analyst price targets** — the requirement's "latest
  price targets" — and is already an authenticated dependency.
- **FinBERT stays excluded**, and the apache-2.0 `distilroberta` alternative does
  **not** cure the problem (same Financial PhraseBank provenance).

Two items still need empirical verification rather than research: Webull
fundamentals response shapes (docs 404 without auth), and which repo our
`webull-openapi-python-sdk>=2.0` pin resolves to — the old one was archived
2026-06-22.

### Deliberately out of scope

Dark pool / ATS data (stale or retail-contaminated), paid flow feeds (inferences
over a tape we can record ourselves), earnings premium harvesting (edge is inside
transaction costs and may be a model artifact), and order placement (Torque's).

## Phased build plan

Each phase is independently shippable and leaves the system working.

### Phase 0 — foundations (no user-visible change)

1. `supabase/migrations/0010_simmer.sql` + `make db-push`.
2. Add `simmer` to the startup grant list; scaffold the `ensure_tool` gate.
3. Extend `gex_snapshots` with volume columns; add `last_volume` and
   `trade_date` to the contract normalizer.
4. Create `simmer_iv_history`; **start recording daily ex-earnings ATM IV, plus
   OHLC for Yang-Zhang.**
5. **Stand up the WebSocket `timesale` recorder** and start persisting the tape.
6. Run the feed-quality reconciliation test during market hours; record the
   answer in this doc.

> Steps 4 and 5 have a time cost that cannot be bought back. Do them first even
> though nothing consumes them yet.

### Phase 1 — the engine, headless

7. `simmer_config.py` — weights, gates, per-ticker rules.
8. `simmer_engine.py` — hard gates, Yang-Zhang RV, cross-sectional VRP
   percentile, expected move (1.2533 × straddle), payoff-integrated EV,
   `Alpha = EV/MaxLoss`, POP at breakeven, delta-solved width. Pure functions.
9. **Market-regime state** — fetch SPY/QQQ/VIX chains each sweep (index data is
   needed even though index *trading* is excluded); compute VIX/VIX3M term
   structure, index put skew vs its trailing distribution, and gamma-flip
   position; expose a single `risk_off` / `stressed` state that suppresses the
   put side.
10. `macro_calendar.json` + the `valid_through` startup assertion.
11. SEC EDGAR `getcurrent` poller, CIK→ticker map, hard-block item list, keyed on
    `acceptanceDateTime`.
12. Earnings calendar with two-source cross-check and week-blocking on disagreement.
13. `tests/simmer/test_engine.py` + `test_gates.py` with checked-in
    input→expected fixtures. **Include a regression test asserting risk-neutral
    EV ≈ 0** — it catches whole classes of pricing error.

### Phase 2 — API and watcher

14. `routes/simmer.py`, full surface behind the gate.
15. `simmer_watcher.py` — 5-minute union-of-watchlists sweep.
16. **Two-tier cache**: `simmer_research_cache` (keyed `symbol`, per-field TTLs)
    behind a single accessor, so tier-1 reuse and invalidation are enforced in
    one place rather than at each call site. Tier-1 is mostly empty until
    Phase 3 fills it with news — build the mechanism now so news lands into it.
17. **Cross-sectional dispersion check** — in the same sweep, flag a sector
    dislocation when a disproportionate share of watched names spike IV together
    while the index regime reads calm; suppress the affected cluster. Start with
    sector tags, upgrade to the pairwise correlation matrix later.
18. Alert state machine with hysteresis; `simmer_alerts` writes.
19. **`simmer_outcomes` table + paper-outcome evaluator** — for every
    recommendation the engine has ever emitted, revisit it at expiry and record
    the one fact that matters: *did the short strike hold?* Reuses the
    `evaluator.py` pattern; needs no broker, no fill, no Torque.
20. **Settings enforcement** — apply per-user thresholds at read/alert time;
    validate `gate_overrides` against the toggleable allow-list on write so a
    client can never disable a locked gate; clamp the short-delta band to
    0.15–0.40. Outcomes keep recording the **engine's** verdict, not the user's
    filtered view.
21. `test_auth_gate.py`, `test_watcher.py`, `test_alerts.py`, `test_outcomes.py`,
    `test_settings.py` (locked gates reject; bounds clamp; calibration
    unaffected by config).

At this point Simmer is fully functional via `curl`. **Validate it there before
building any UI.**

> **Why outcome recording is here and not in Phase 5.** This data only accrues
> forward. If the engine starts emitting recommendations in Phase 2 and nothing
> records what happened to them, then Phase 5 begins with an empty table — you'd
> have run a live engine for months with no idea whether it was right. Paper
> outcomes are cheap (the chain data needed to answer "did the strike hold?" is
> already being fetched) and they are the only way the composite weights ever
> stop being guesses. **Start the scorekeeping the day the engine starts
> scoring** — same logic as starting the tape recorder in Phase 0.

### Phase 3 — news and sentiment

22. Alpaca news client (REST backfill + WebSocket live) with wire-RSS fallback;
    headline-cluster dedup (Jaccard ≥ 0.70 / 6h). Store derived outputs and
    headline+URL only — never re-host article bodies.
23. Gemini client — structured output, clamping, article-id-keyed caching so only
    *new* headlines are ever scored.
24. Velocity detector (NB tail-p, seasonal baseline, EB shrinkage, min-cluster gate).
25. Sentiment persistence with asymmetric half-lives and the earnings gate.
26. Wire sentiment in as **side-selection and veto only**.

### Phase 4 — frontend

27. Scaffold `simmer/ui` (SvelteKit 5 + TS + Tailwind v4 + `adapter-static`);
    port `app.css` from Matrix; deploy an empty shell to validate the pipeline.
28. `deploy-simmer`; CORS, Turnstile and Supabase allow-list updates.
29. AuthGate → ProductGate → AppShell → WatchlistManager → ReadinessCard.
30. SSO ticket hand-off — **update Matrix in the same PR**; SSO is symmetric and
    half of it is useless.
31. **SettingsPanel** — presets (Conservative/Balanced/Aggressive) front and
    centre, Advanced drawer behind them, and active overrides surfaced **on the
    readiness card** rather than only in settings.
32. Charts: `GexWallChart`, `IvRankGauge`, `ExpectedMoveViz` (load the `dataviz`
    skill first). Surface **two POP numbers — market-implied and forecast — since
    the gap between them is the edge.**

### Phase 5 — closing the loop on *real* fills

Paper outcomes already exist from Phase 2. This phase upgrades them to actual
ones and puts the results on screen.

33. **"Send to Torque" hand-off**, writing a `simmer_positions` row: the
    recommendation, the **actual fill price**, and the exit targets. This is what
    turns a paper outcome into a real one.
34. **Predicted vs achieved credit** — feeds straight back into the fill model,
    so the ranking gets more honest the longer the product runs.
35. **Calibration surface** — forecast vs realized POP, and per-component
    predictive value, so components that don't predict can be *retired*.
36. **Public scorecard** — live, timestamped, including losers. No competitor in
    the category has third-party-audited performance; publishing a falsifiable
    one is a cheap and durable differentiator.
37. Email alerts via the existing `emailer`.

> This loop is the only genuinely durable asset in the design. A screener can
> never close it (it never sees a fill); a broker will never build the engine
> (liability). Simmer is the only party that can hold both ends.

### Deferred to v1.1 — not on the critical path

38. **Short interest + days-to-cover as a call-side squeeze veto.** Ingest the
    free FINRA short-interest file (semi-monthly) and daily short-sale volume;
    compute `days_to_cover`; block bear calls and the call leg of iron condors
    above the configured threshold. Nothing else depends on it, so it lands after
    the core engine is proven. *(Use short **interest**, not daily short volume
    as a level — see the market-maker hedging caveat in Data sourcing.)*

39. **Turnstile-verify account creation on `/auth/signup` (both products).**
    Today nothing bot-verifies signup. Matrix *renders* a Turnstile widget on its
    gate, but that token is only ever posted to `/session/anon` to mint the
    anonymous teaser session — `auth_proxy.py` never checks a token on
    `/auth/signup` or `/auth/login`. The only protection on those endpoints is
    the IP-keyed limiter (`rate_limit_auth_per_min`, default 10/min, active only
    when `auth_enabled=true`), which a distributed bot rotating IPs walks past.
    Exposure is Supabase account spam plus confirmation emails burning the Brevo
    send quota.

    Fix is **backend-first, and covers Matrix and Simmer at once** since they
    share the endpoint: add a Turnstile verify helper in `auth_proxy.py`, require
    the token on `/auth/signup` (login can stay on rate-limiting alone —
    weigh the friction), then render the widget in Simmer's `AuthGate.svelte`
    and send the token from both UIs. Note Simmer already has
    `__EDGELANE_TURNSTILE_SITE_KEY__` baked by `stage_simmer()`, so no deploy
    config changes — but `simmer.facades.trade` must be added to the widget's
    allowed-hostnames in the Cloudflare dashboard, or it fails with `110200`.

    ⚠️ Don't mistake this for a Simmer-only gap: adding the widget to Simmer's
    gate *without* the server-side check buys nothing but a spinner.

40. **Finnhub webhook (real-time news push).** Finnhub can POST new articles to
    a public endpoint signed with a webhook secret, giving instant news→alert
    instead of waiting for the 15-minute news refresh. Needs an inbound
    `/webhook/finnhub_news` route + signature verification (the webhook secret
    exists in config but is unused for now). Deferred — the poll path
    (`SIMMER_NEWS_PROVIDER=finnhub`, primary→fallback) already covers coverage;
    this is a latency upgrade.

    **Key unknown to resolve when built — ticker attribution.** The callback must
    determine WHICH ticker(s)/company each pushed article is about before
    scoring/bucketing. Preferred: read the symbol(s) from the callback request
    body IF Finnhub provides them — *verify the webhook payload schema first*, it
    may carry `symbol`/`related`. If the payload does NOT carry the symbol,
    EdgeLane must derive it — entity-extract from the headline/summary and match
    against the active watchlist symbols (Gemini is already entity-aware) — then
    bucket the article to that ticker, **dropping articles that map to no watched
    symbol**. This attribution step is the key open question; the poll path
    sidesteps it because `company-news` is queried per-symbol.

### Sequencing note

Phases 0–2 deliver a working engine with **zero external dependencies beyond
Tradier**. Phase 3's provider choice is the only thing gated on outstanding
research, and it is deliberately last among the backend phases so it cannot block
anything else.

---

# Appendix A — The original Simmer brief (2026-08, verbatim)

```text
Simmer-Let it simmer. We’ll tell you when it’s ready

I want a new page as a tool calling it simmer. Concept is user adds a ticker asking the simmer enginer to cook and analyze what it does it fetches the news around it from the last 24 horus,
picks IV, GEX, DEx, premium skews, latest price targets all that and picks next  expiration or let user pick one (but user can pick only one expiry date) by when it might be fully baked ready to be enjoyed its premium through spread selling. the
main purpose of the tool is to generate consistment income- should be monitorign the user added tickers and alert the ones ready most to be served to collect big premium. The way legacy ui 
does things when "deted bias" was it same way it would pick the given ticekr and start working on it on all those different legs. It doesnt have to be anotehr jsx, could be a direct copy fo the
market ui logic (if thats the better logic for gex aand otehr wall detection or premium analysis) rateher than legacy ui but you can coy its TEX, VEX concepty if usefule here. Build the
front end Svelte 5 / SolidJS but it should resemble the edgleage matrix like multiuser signup/signin model with each users settings and auth and watched tickers saved seprately in the db table. let if work off of existing
in a different simmer specefic table taht would have relation to user profiels. In profiels products enabled make a new prodcut named simmer and make it enable/dsiable for the user. It should pick the users browser session as well 
if suer already singed in from edgelane matrix and browse to simmer it should let him in as long as the product is enabled for him and vice versa. It would be deployed and manaed uder different 
targets like deploy-smr-fe . New deploymen under new vercel app simmer-edgelane.vercel.app

for backend it could use same backedn engine for now but on a different endpoint like /simmer for all its operations excep auth which already being handled by the main backend component and routed accordinlgy.

here are the highlevel requirements: 
Okay, so I have an idea to build an indicator or some kind of watchdog engine that would track the recent lovable names like MU or SNDK or any other AI bottleneck stocks, or if I mention a particular ticker. But the idea is it would watch all the recent news on that particular ticker, extract the sentiment from that, and also it would need to find how the order volume looks like for today and let's say next few days to a week in order to determine where the premium or price gonna go very immediately, maybe tomorrow or in a couple days. Really, the idea is about picking the right sentiment as of right now and if there's gonna hold unless a major groundbreaking catalyst happen in the industry or something like that. I need this in order to play only spreads and mostly credit spreads to collect premium. Do you think something like that could be built? Then what would be the crucial data parameters? Could you list them? 

Yes, absolutely. Not only can this be built, but what you are describing is essentially the architecture of a modern quantitative sentiment-and-flow engine used by proprietary trading desks and advanced retail analytics platforms.

Because your end goal is specifically selling credit spreads to collect premium, the engine’s job isn't just predicting direction; it is predicting where price is unlikely to go and whether option volatility (premium) is overpriced.

Here is a breakdown of the exact data parameters and architecture you need to feed into this engine.

1. Sentiment & Catalyst NLP Engine (The "News & Noise" Module)
This module measures the narrative driver and checks if a sudden catalyst could ruin a credit spread.

Real-time News Sentiment Score (NLP): Natural Language Processing (using models like FinBERT or an LLM pipeline) parsing ticker news feeds to generate a continuous score from −1.0 (extreme panic) to +1.0 (extreme hype).

News Velocity & Spike Detector: Measures the volume of news headlines per hour. A sudden 300% spike in headline frequency—even before sentiment is fully scored—usually precedes immediate volatility.

Catalyst & Event Lockout Flag: Boolean parameter checking for upcoming binary events (Earnings releases, SEC filings, analyst days, major semiconductor conferences, or CPI/FOMC releases).

Credit Spread Rule: Never sell credit spreads inside an unpriced catalyst window unless IV rank is astronomically high.

2. Options Order Flow & Smart Money Module (The "Direction" Engine)
You cannot predict future volume directly, but you can read where volume is aggressively flowing right now to infer multi-day institutional positioning.

Net Premium Flow (Buyers vs. Sellers): Total dollar volume spent on calls vs. puts. Crucially, this must differentiate between orders filled at the Ask (aggressive buyers pushing price) vs. Bid (sellers writing options).

Sweep & Block Order Aggression: Captures large institutional multi-exchange orders ("sweeps"). A cluster of $500k+ OTM Call Sweeps indicates immediate directional bias for the next 24–72 hours.

Volume to Open Interest (Vol/OI) Ratio: Identifies whether high daily volume is new positioning (Vol > OI) or just old trades closing out (Vol < OI).

3. Structural Market Maker & Volatility Metrics (The "Credit Spread Edge")
This is the most crucial layer for selling credit spreads. It tells you where the price will stall or bounce, allowing you to pick safe short strikes.

Gamma Exposure (GEX) & Delta Exposure (DEX) Walls:

Zero Gamma Level: The inflection point between high volatility (trending) and low volatility (mean-reverting).

Call/Put Gamma Walls: The absolute price levels where market makers are forced to buy/sell shares to hedge. These act as natural ceilings and floors for the stock over the next 1–5 days—the exact spot to place your short strikes outside of.

Implied Volatility Rank (IVR) / IV Percentile: Compares current IV to its 52-week high/low.

Credit Spread Rule: Only sell credit spreads when IVR is high (e.g., above 40–50%). This ensures you are getting paid maximum premium for your risk.

Expected Move (1-SD & 2-SD Ranges): Derived from the current price of the At-The-Money (ATM) straddle for the upcoming expiration. Your engine should automatically place credit spread strikes outside the 1-Standard-Deviation expected move.

Volatility Skew & Term Structure: Measures whether front-week options are significantly more expensive than back-week options (Backwardation vs. Contango). High front-week skew means panic is priced in, creating ideal short-term credit spread selling conditions.

4. Technical Guardrails & Anchor Levels
Anchored VWAP (Volume-Weighted Average Price): VWAP anchored from major swing highs, swing lows, or earnings days. Institutional order algorithms execute around these anchors.

Dark Pool Print Concentrations: Aggregated price levels where massive off-exchange equity trades settle. These act as multi-day support/resistance magnets.

How the Engine Makes a Decision (Composite Scoring Example)
To put it all together, your watchdog script would calculate a Composite Confidence Score for a ticker (e.g., Micron - MU):

Sentiment Score: +0.75 (Strong positive AI memory demand headlines)

Order Flow: $2.5M net call sweeps at the Ask (Bullish)

Volatility Rank: IVR is at 62% (High premium available)

Structural Wall: Massive Put GEX Wall identified at $95.00; 1-SD Expected Move points to $94.50.

Engine Output:

"Bullish bias confirmed. High IV detected. Recommend Bull Put Credit Spread with Short Strike at or below $95.00 (below GEX Wall & Expected Move) for Friday's expiration. Estimated Win Probability: 86%."

so other than existing options data analysis it should add those other avenues as well. It could be useful for tickets pre/post eanings or any big event coming up or PR stuff like that.
for news sources and sentime analysis let it define mulitple providers like - tradivng view news, wor webull ticekr news or semtime (if available over api), for raw news you'd have to user gemini api for sentiment pick
for block trade and darkpool data i have no idea : make best suggestin if any reasonable function api out there to meet those need . Rest I guess you could steal from tradier/yahoo plumbing that we already built for matrix and torque ?

I need it a fully funcionl app that'd be actually useful to collect optimal premium for the ticker , not a toy to begin with based on my requirmetns. Form a multi agent team, do 
deep analysis and how market standard solves this problem. Write a technical impl spec in docs folder for it. put its code in new simmer folder in the root like market. Follow the existing 
project architecure and practice. It wont be like a page living in the backen only like torque, but more like edgelane matrix. Do any major gap analysis,  feel free to make suggestion and if you see something 
crucial missing to achieve the targeted goal. So for this the backend shoudl have a different simmer_config and I belive the engine could watch the addet tickers in every 5 minutes or so.
```

### 18.20 Test trades: confirmed volume moves with no public reason (owner, 2026-12-24)

**Why.** In the first three sessions the reason search found a reason for 2 of 41
volume moves, so "needs a public reason" blocks nearly every one of them. Of the six that
the stock and the options both confirmed, one ran on (SNDK, Dec 24) and one reversed
(MRNA, Dec 23). The rule stays; these trades measure what it keeps out.

**What.** A volume item that reached tier `strong` (stock ∧ options), whose reason search
ran and found nothing (`verdict.data.fail == "none"`), books a **test trade**:

- The item is unchanged for everyone: outcome `unconfirmed`, decision "no public reason
  found", `decision.data.unexplained`. It is **not a signal**, never a would-trade, and it
  does not count as an earlier call of the same move (`_fires`).
- The booking is the item's `test` step (`analyst._test_trade`, `deps.on_unexplained`).
  One per move: a second one for the same ticker and direction inside `same_move_min`
  is recorded as "this move already has one". A refused booking may be tried again.
- Not booked for `stock_only` (options neutral, closed or missing), for a reason that was
  found but points the other way or is too weak, or when the search did not run (cost cap,
  LLM error) or its answer could not be read.

**Where it is booked.** In the listeners' own ledger, partition `listen_test` of
`pa_paper_trades` — **never a user's paper account**. A row in a user's paper account can
be copied to a live broker order (a user with "RQ tickers only" off), so a test must not
create one. `service.build_test_trader` builds a second `ListenTrader` with
`trader.LocalBook` (gives the trade an id, writes nowhere), one holder that is no user
(`TEST_HOLDER`), and the default stop / target. Everything else is the news paper
trader's: contract choice, entry at the ask, exits, the 5-minutes-before-the-close
flatten, the booking window (tier `unexplained` is not a late tier, so nothing after the
cut-off) and the limits — counted on the test ledger alone, so a test trade never takes
a user's slot.

**It never competes with a real trade.** The test trader reads market data at "confirm"
priority (`TraderDeps.read_priority`): during a Tradier back-off its booking and its exit
pass are held at once (the pass is skipped, counted as `held`, not an error), while the
news paper trader's reads ("trade") are never held. A real trade's option read has a lock
of its own in `OptionsWatch` (`(ticker, is a trade read)`), so it never waits behind a
baseline, a confirm or a test read of the same ticker. The booking window is checked
again after the option read, for both traders.

**A reason is a reason.** News that was found but points neither way (direction none /
mixed / unclear) is `fail: "no_direction"` — "the reason found points neither way" — and
books no test trade; only a search that itself reported nothing does
(`verdict.data.found_nothing`).

**The same move in both ledgers.** If a reason becomes public later, the next volume item
of that move fires as a normal signal. Its decision carries `test_trade_of` (the item
whose test trade came first), because that test trade is no longer a clean "no reason"
case. Leave those out when judging the rule by the totals.

**Reading the result.** The admin Listeners page shows the ledger's totals (booked,
closed, won, net, average return; `snapshot()["test_paper"]`, re-read every 5 minutes)
and each item's test trade; closed trades older than 90 days leave with the clean-up, so
the totals cover the last 90 days. Users see nothing of it (`public_api` reads the `paper`
step only). Switch: `paper_test_unexplained` (default on); `paper: false` stops it too.

### 18.21 One read per headline, on the cheapest Gemini model (owner, 2026-12-24)

**Why.** Each news item was read twice: a free model screened it (`judge`), and Gemini 3.8
Flash re-read the survivors with more context (`verdict`). The free models kept failing
(timeouts, rate limits), so Gemini did both reads — the same model twice, up to 26 s of
delay, and the two answers could disagree on one headline (Moderna, Dec 24: 0.60 then
0.50 against a bar of 0.60).

**What.** One read, the item's `verdict` step (`analyst._read`): the model sees the item,
the day's story so far and the other items heard for the ticker today, and its answer
decides — pass, `weak`, or `repeat` (relevant but not new); relevant ∧ new adds the story
line. There is no `judge` step on new items; old rows keep theirs. Live from the
2026-12-28 session (decided 2026-12-24; the market is closed on the 25th).

- **Model:** `llm.read_model`, default `gemini-3.5-flash-lite` — the cheapest Gemini
  model this account can use (2.5 Flash-Lite is closed to new users). `""` switches it
  off (the main model reads). Built once per model name (`TieredLLM._fast`).
- **Fallback:** a failed, slow (`llm.read_timeout_s`, 8 s) or unreadable answer goes to
  the main Gemini model (3.8 Flash), and from there to the OpenRouter paid tier exactly
  as before; the step carries `fallback_from`. The closed window, the cost cap and an
  unread spend end it at once. The free OpenRouter models are no longer asked.
- **Cap share:** the read is a `normal` call, like the first read it replaces, so the
  last share of the day's cap stays with the reason search; the bigger model's fallback
  read is `breaking`.
- **Outage guard:** a Gemini model that fails three extract calls in a row is paused
  for 60 s, then twice as long after each failed try, up to 10 min
  (`GEMINI_FAILS_TO_PAUSE`, `GEMINI_PAUSE_S`). A timed-out call is booked at its full
  estimate, so without the pause an outage would spend the day's cap in about 155
  headlines. A paused model costs nothing; the chain goes on to the next one. Only a
  call sent after the last pause ended counts as a new try (a burst of headlines in one
  blip pauses for 60 s, not 10 min), and an answer ends the pause at once.
- **The market desk's triage** (`desk_json`) goes the same way: the cheap model, then
  the main one; the free tier only when there is no cheap model.
- **Not changed:** the reason search for volume moves and options items, the desk's
  later steps and the source map still use the main model (they search the web).
- **No Gemini at all** (`llm.one_read` False): the two reads remain — the free models
  screen, the paid tier re-reads what passed.

**Measured before the switch** (79 real headlines of Dec 22–24, same prompt, no context):
3.5 Flash-Lite agreed with 3.8 Flash on 68 of 79 pass / fail calls, answered in 0.9 s
against 2.5 s, and passed 14 headlines against 5 — it is the more generous reader, so more
items reach the stock and options checks, which still decide. If it proves too loose,
change `llm.read_model` (no deploy) or raise `min_sentiment` / `min_materiality`.

**Prices are dated** (`research.token_price`, `PRICE_CHANGES`): 3.8 / 3.6 Flash double on
2027-01-01 per Google's price list (read 2026-12-24), and the cost ledger follows from
that day. 3.5 Flash-Lite is 0.30 / 2.50 per 1M tokens (the table had 0.10 / 0.40).
The public path words a volume move whose reason points neither way as such
("The reason found points neither up nor down."), not as "no public reason".

### 18.22 Coverage: is a listed source actually read? (owner, 2026-12-24)

**Why.** The source map lists where a company's news is first published: X accounts,
press wires, the investor-relations page, other web pages. Listeners exist for X and for
two wires' general feeds only. On 2026-12-24, 23 switched-on sources on 12 watched tickers
had nothing reading them (16 investor-relations pages, 4 web pages, 3 GlobeNewswire), and
the page showed them the same as the ones that are read. Owner: a source that is switched
on and not read must show as a fault, with the reason on hover — not as a quiet label.

**What** (`listen/coverage.py`, pure; admin Listeners page only; nothing here changes
what is listened to). Each source row gets `coverage = {state, text, last_at}`:

| state | meaning | fault |
|---|---|---|
| `live` | a listener reads it | no |
| `listed` | on file; no listener reads that kind (`ir`, `web`, `rss`, `stocktwits`, a wire whose feed is not polled) | **yes** |
| `held` | meant to be read, not right now: over `x_max_handles`, a wire feed that refuses us or does not answer, an X account not followed for this ticker yet (waiting for its account check or the next rules sync), the listener is off / down / has no key / at its cap, the ticker is not in the targets | **yes** |
| `off` | switched off by hand | no |
| `rejected` | switched off by the automatic X account check; the reason from its note is shown, and switching the row on follows it anyway | no |
| `na` | does not apply (a fund has no SEC company number) | no |

A fault can be `transient`: it shows on its row, but is not counted on the ticker button
or in the warning line. Transient = it passes by itself within minutes (a new X account
waiting for its check or the rules sync, a feed that timed out once) or the listener's own
pill already shows it (down / off / no key / key rejected / cap; "key rejected" —
a configured key the provider refuses — is its own state since 2026-12-29, red, and
never worded as "no key"). A wire feed answering HTTP 4xx is not
transient. Counting listener outages per source made the warning flap on every X
reconnect.

- A listener that is `closed` for the night or `starting` is not a fault.
- `last_at`: the newest stored item of that source for the ticker in the last 30 days
  (`store.last_heard`: platform, author, heard_at only). A failed read → labels stay,
  `last_known` false.
- The listeners answer: `XStreamListener.follows(handle)` (+ `rule_problems`: when X
  did not accept every rule the row says so), `WiresListener.feed_names()` /
  `feed_states()` (per feed: the listener stays "up" while one feed works),
  `EdgarListener.covers(ticker)`.
- An X account is live for a ticker only when `Targets.x_handles[handle]` holds that
  ticker: an account followed for another ticker or for the market desk is not read
  for this one. Desk-added (on-demand) tickers are in the targets and count as read.
- **Where a fault shows:** the row (amber "! not read", the reason under it and on hover),
  the ticker's button (amber `!`, count in the tooltip: `tickers[t].not_read`), and one
  line in the overview's `warnings` (`fault_warning`: count, tickers, the top reasons).
  With listening switched off as a whole the page says that instead.
- **Adding a source** of a kind nothing reads answers `not_read: <reason>` and the form
  says so; the add form marks those kinds from the overview's `unread_platforms`.
- **Also read for this ticker** (`coverage.feeds`): the feeds that need no source row —
  Benzinga by ticker symbol, SEC filings by company number, and a wire's general feed
  when the ticker has no row for it.
- A failure in the labels never fails the page: the detail's `coverage` is None and the
  rows carry no label.

**Not built — the gap itself.** Nothing reads investor-relations or web pages. Of the 23
mapped investor-relations pages only 5 answer a plain automated request (most refuse it,
which is not worked around), and GlobeNewswire's feed refuses too. Open with the owner:
read the pages that allow it, or stop the source map listing kinds nothing can read.
*Decided 2026-12-25: neither — the pages are kept as reference and are not a fault; see
§18.27.*

### 18.23 A company name is read once, saved, and never read while the market is closed (owner, 2026-12-25)

**Why.** The owner expects no Tradier read while the market is closed. The listeners'
company-name lookup (§18.3, `names.CompanyNames`: one batched stock-quote read) kept
names in memory only and read them again every 24 h per ticker, and at every engine
start, whatever the hour — so also on holidays, at weekends and overnight. The owner's
question: why is there a daily lookup at all, when a ticker's name does not change?

**Why a lookup exists.** The watch list keeps only the symbol. The listeners need the
company's name to match a press release that does not print the ticker and to check that
an X account belongs to the company. The price bars and option chains read for every
watched and RQ ticker do not carry it; only the stock-quote read does.

**What.**

- **Read once, saved.** The `description` column of the ticker's row in
  `pa_ticker_state` (migration 0063, §18.24) keeps each name. `CompanyNames` loads the saved names at its first refresh (a database read,
  at any hour; tried again each refresh until it answers) and reads from Tradier only a
  ticker that has no name yet — then saves the batch in one write (it runs under the
  service's lock, so not one write per name). A named ticker is never read again: no
  daily repeat, no read at an engine start. A ticker with no name yet is asked again
  every 15 min (`RETRY_S`), whether the read failed or Tradier had no description.
- **No read while the market is closed.** `ListenService.refresh_registry` calls
  `names.refresh(tickers, read=self.in_window())`: outside the listening window (trading
  days, `listen_start`–`listen_end`) only the saved names are used. Nothing uses a new
  name outside the window: the listeners, the X account check and the source map all run
  inside it. A ticker added while closed shows its symbol as its name until the next
  window.
- **The tick that opens the window refreshes first.** `step` runs the full refresh
  (settings, exclude list, tickers, names) on the tick where the window turns open, even
  if the last refresh was seconds ago — so a new ticker's name is read before any part
  starts.
- **An analyst follows its company's name.** A `TickerAnalyst` is made once, outside the
  window too, and used to keep the name it was made with. `_sync_analysts` now sets
  `analyst.company` whenever the name differs — for watched tickers and for the desk's
  on-demand ones (`tickers_company_od` is brought up to date in `refresh_registry`).
  This also ends an older fault: a ticker whose name read failed at start kept its symbol
  in every AI prompt until the next restart.
- **An X account is not judged before its company's name has had an answer.** The
  account check compares a profile with the company's name; with no name it fails the
  account ("can't confirm company"). `CompanyNames.unread(ticker)` is true while the
  ticker has no name and no answer yet (never asked, or the last read failed), and
  `run_x_verify` leaves a watched ticker's rows waiting while it is. A ticker Tradier
  answers without a description is not unread, a ticker that has a name is never unread,
  and rows of tickers that are not watched are judged as before.
  *(§18.25 made this finer: a row is looked up at once and can pass without the name —
  only a rejection that needs the name waits — and a ticker nobody follows, whose name
  was never asked, can no longer be rejected for it either.)*

**Limits.** A company that is renamed (or a symbol that passes to another company) keeps
its saved name until `description` in its `pa_ticker_state` row is set to null **and the
engine is restarted** — a running engine keeps the name in memory; the first window after the
restart reads it again. A batch whose save fails stays in memory and is read from Tradier
once more after the next engine start. The market calendar
read that tells the listeners the day is closed is unchanged — and so is its fallback: a
day the calendar could not be read for counts as a normal weekday (`hours.fallback_day`),
the same choice the shared `simmer_hours` makes. On a holiday with the calendar
unreadable the listeners would therefore run until the calendar is read (review MEDIUM 2,
2026-12-25: left for the owner — the alternative, closed until read, stops listening on a
normal day during a calendar outage).

### 18.24 One row per ticker: where it was left (owner, 2026-12-25)

**Why.** Asked how per-ticker data is managed, the owner decided: the company name and a
ticker's live state (price, volume, options, the day's story) are small, belong in one row
per ticker, and should stay when the ticker is unwatched — "then we know what was the last
state and story on that ticker". Until now that state lived in memory only (plus the
90-day minute history), so there was nothing to keep.

**What.** `pa_ticker_state` (migration 0063), one row per ticker the listeners have
followed, written by `listen/ticker_state.py` (`TickerState`) and `names.py`:

| Column | Holds | Written |
|---|---|---|
| `description` | the company's name from the market-data quote | once per ticker (§18.23) |
| `watched` | the listeners follow it now for a user's watch list (admin included) or the RQ list | when that changes, at any hour |
| `day`, `price`, `price_at`, `day_open`, `day_high`, `day_low`, `volume` | the last trading day it was followed, from the tape's 1-minute bars | every 15 min while listening, and at the closeout |
| `options` | the newest near-the-money option reading of that day (the minute archive's packing; none before the options open) | same |
| `story` | the day's story lines for the ticker (the newest 40) | same |

- **While anyone watches it** the state is rewritten through each trading day:
  `_state_tick` every `EVERY_S` (15 min) while listening, and `_state_close` once at the
  closeout — after the minute data's last write (which reads the final minutes' bars) and
  before the day's memory is dropped. One database write for all tickers. A ticker with
  no bar that day is left as it is. The listeners follow every ticker that any user or
  the RQ list watches, so one remaining watcher keeps a row updating.
- **When nobody watches it** `sync_watched` marks the row `watched = false` at the next
  refresh (any hour — a database write, no market data) and nothing else in it changes:
  it keeps the last price, option reading and story. Watched again, it is marked `true`
  and the old state stands until that day's first write.
- **Never from an unread watch list.** The marks are written only after the watch list
  was read at least once in this process; a failed read is not "nobody watches anything".
  A failed table read or write marks nothing and is tried again at the next refresh.
- **`watched` is "followed by the listeners"**, the same set whose state is rewritten
  (`ListenService.tickers`). A ticker on a watch list that the listeners do not follow —
  excluded from the news, or over the listeners' ticker limit — is unwatched here,
  because its row is not being updated (review LOW 3, 2026-12-25).
- **A desk-added ticker** (followed for one day, on no watch list) gets its state written
  with `watched = false`.
- **A restart never shortens a row** (review MEDIUM, 2026-12-25). The story and the last
  option reading live in memory and a new process starts without them, so a restart the
  same day would have written an empty story over the saved one. Before a process's first
  write for a day it reads the saved rows of that day (`_load_base`): saved story lines
  are merged with ours by item (`merge_story`, ours wins, time order, newest 40) and the
  saved option reading is kept until we have one. If that read fails nothing is written.
- **The closing write is tried again.** `_state_close` makes up to 3 tries 5 s apart
  inside 60 s, and the day counts as written only when one went through — otherwise a
  later closeout pass (a restart the same evening) tries again.
- **A number that is not finite is written as null** (`finite`): one bad reading must not
  make the whole batch fail.
- **Not rolled off.** Neither `pa_roll_off` nor the minute archive's roll-off knows the
  table: one small row per ticker is kept for good.
- **No market-data calls.** It copies what the tape, the options watcher and the analysts
  already hold.

**What it is not.** A record, not a resume point: the listeners still start every day
fresh (owner, 2026-12-22) and nothing read from the row feeds a decision or a trade. The
only thing reused from it is the company name. The pages show watched tickers only, so an
unwatched row is not shown anywhere yet. Health: `ticker_state` in the listeners' health
(rows saved, errors, tickers kept, watched).

### 18.25 The X account check: the company's website counts, and a rejection is judged again (owner, 2026-12-25)

**What was wrong.** The check switched off companies' own accounts. Of the 34 X rows
switched off on 2026-12-25, all 34 were switched off by the check, and a look at the real
profiles showed three causes:

| Cause | Example |
|---|---|
| The company name comes from market data and is the **legal** name; the account uses the **brand** | `@SpaceX` does not contain "Space Exploration Technologies"; "John Deere USA" does not contain "Deere & Co" |
| A one-word name is too loose to match as text (§18.2: "Strategy", "Target"), so only the full legal form was tried | "Lumentum" vs "Lumentum Holdings Inc"; "Arm" vs "Arm Holdings plc American Depositary Shares" |
| A flat 5,000-follower floor | `@monolithicpower` (939, since 2011), `@AsteraLabs` (2,947) |

And a rejection was final: the service loaded enabled rows only, so a row switched off was
never looked at again — not after a rule change, not after the account grew.

**The website on the profile ties an account to its company** (`x_verify.py`). Every
ticker's source list already holds its investor-relations and web pages. `company_sites()`
turns them into the ticker's own sites (`https://ir.spacex.com/news/` → `spacex.com`),
leaving out hosts many companies share (`SHARED_HOSTS`: X itself, link shorteners, wires,
news and quote sites, hosted IR platforms) and any site two tickers share. A row that
claims to be the company or one of its people passes the identity test when the profile's
website (`url` / `entities.url.urls[].expanded_url`, now asked for in `USER_FIELDS`) is one
of those sites. The name / bio / cashtag match still works as before; the site is a third
way in.

It is evidence of *which company* an account belongs to, exactly like the name — not proof
against an impersonator, who can copy a link as easily as a name. That is still the job of
the follower floor and X's organisation check:

| Account | Must have |
|---|---|
| Organisation-verified by X (business / government) | nothing more |
| Anyone else | ≥ 5,000 followers (`MIN_FOLLOWERS`) |
| The company's own small account: its profile links the company's site | ≥ 500 followers (`SITE_MIN_FOLLOWERS`) **and** an account at least 2 years old (`SITE_MIN_AGE_DAYS`, from `created_at`; an unknown age counts as new) **and** the company itself in its handle, name or bio — the site's own name (`monolithicpower` for monolithicpower.com, 4+ letters), a company alias, or the cashtag (`_carries_company`). A link alone is not enough for an account this small: anyone can put one on an aged account. |

**An account that says it is no longer active fails** (`INACTIVE_RE`, every row, the desk
too): `@intelnews` — "This account is no longer active… please follow @Intel".

**A row waits instead of failing when the company's name is not read.** `judge_user(...,
named=False)` answers `(None, "company name not read yet")` where the verdict needs the
name; `verify()` records nothing for it. The service's `can_fail(ticker)` is true only for
a followed ticker whose name read has had its answer. So a row is looked up at once and
can pass by its website; a failed name read cannot switch it off; and a ticker nobody
follows — whose name was never asked — can pass but not be rejected for it.

**A rejection is not for ever.**

- `ListenService.refresh_registry` reads every source row (one read, as before) and keeps
  the rows the check switched off in `off_x` (`HandleVerifier.switched_off`: auto X rows,
  disabled, a "no" mark).
- Those are judged again when the mark is older than 7 days, or was made before
  `RULES_DAY` — the day the rules last changed. Bump `RULES_DAY` with any rule change and
  every old verdict, pass or fail, is judged again under the new rules (a stale pass stays
  followed meanwhile).
- The engine does this for tickers followed now (`recheck_x`); an unwatched ticker's rows
  wait until it is watched again, so nothing is looked up for them. The same now holds
  for rows waiting for their first check (`pending_x`): only a followed ticker's rows and
  the desk's are looked up.
- A row that passes is switched back on (`enabled = true`, an `[x:ok …]` mark). A row that
  fails again gets a fresh mark and is left for another 7 days.
- `POST /simmer/path-a/listen/x-recheck` (admin) judges every switched-off row now, any
  ticker, any hour — an X lookup, never a Tradier read; the lease and the kill switch still
  apply. It answers `{switched_on, still_off, waiting}` with handles and reasons only.
  Lookups are counted toward the day's X cap as always.

**The owner's switch always stands.** Three things make it so:

- Switching by hand (`POST …/sources/enable`) a row that carries the check's "no" mark
  rewrites the mark to `[x:no <date> by hand; the check said: …]` (`hand_mark`). That is
  a rejected account switched on, and also one the owner had switched on earlier and now
  switches off. From then on the check never judges it — followed while on; when off it
  shows "Switched off by hand" and is not switched back on. A row the check never
  rejected, and a row the owner typed, are a plain switch as before.
- The check writes a verdict only if the row is still as it was judged:
  `set_source_check(…, was=(enabled, note))` adds both to the update's filter, so a row
  the owner switched while its lookup was running is left exactly as the owner left it
  (and is judged from its new state at the next run).
- A hand-switched-off row with a pass mark has no "no" mark, so it is never in `off_x`.

**A failed lookup is not repeated for 15 minutes** (`LOOKUP_RETRY_S`). The listener books
each lookup toward the day's X cap before the call, and the service starts the check on
every tick while rows wait. Without a pause a lookup that keeps failing — sign-in down,
X answering 5xx — would use up the day's 2,000 units in about a minute and stop the X
stream for the day; with every old verdict due at the first open after a rule change
that is ~190 units a try. Rows already looked up are still judged from the cache
meanwhile; the admin's own re-check tries once regardless. The service also reads the
day's X count before the first check (`_seed_x_usage`), so a check that runs before the
stream has started is not refused — and paused — for a count nobody had read yet.
`x_checks.paused` shows the pause.

A site two tickers share ties an account to neither — also when they are two share
classes of one company (GOOGL / GOOG). Those accounts fall back to the name rule: the
safe direction.

**Still switched off, and why that is right.**

- `@elonmusk` for SPCX: nothing on the profile ties it to the company (no website, a bio
  that is one link), and every post would be billed. The owner can switch it on by hand.
- `@MicroStrategy`: now "Software branch of @Strategy", linking a different site.
- Former executives (`@PGelsinger`, `@nirzuk`), accounts that no longer exist, accounts
  with a handful of followers.
- General news services listed under a ticker (The Fly, Benzinga): the label is not
  "reporter / analyst", so they count as a claim to be the company and fail. Left as is on
  purpose: a rule is `from:<handle>`, so following one bills every post it makes. Whether
  to follow such accounts belongs with the market desk (open owner decision).

Health: `x_checks` gains `switched_off` and `recheck_due`. Tests:
`tests/path_a/listen/test_x_recheck.py`.

#### 18.25a Products and people: tied through the company's own account (owner, 2026-12-28)

ANT's source list came back right — the company, its flagship product (@claudeai), its
CEO and a co-founder — and the check switched the last three off as "name/bio doesn't
name Anthropic, PBC". None of them spells the legal name, none links the company's
site, and the one-word name is too loose to match as text.

Two more ties, each to the company's **own** account: the ticker's accepted X row
labelled as the company's own ("company", "official", "IR", "investor relations" —
not "company president" or "activist investor"; `x_verify.is_company_label`) that is
itself proven by X's organisation check or the company's site on its profile, or was
typed by the owner (`company_anchors`). The same kind of row judged in the same run
counts too, and is judged first. An account that passed by a name or a mention is
never an anchor, so one wrong row cannot let others in.

1. **X's organisation badge** (`affiliation` on the looked-up profile): the company's
   account has marked this one as its own. The account cannot give itself the badge.
   So the badge also stands in for the follower floor (DDOG's chief executive has
   4,063 followers, the company's badge and the company's site; he was switched off
   as "4063 followers < 5000"). A mention does not: anybody can write one.
2. **The bio names the company's account** (`@anthropicai`) as where the account is
   now. A mention after "past", "former", "ex", "previously", "retired" … in the same
   line or sentence, or followed by "alum", does not count ("Investor. Past: @intel,
   @amd" is not Intel). Free text is never fully covered: "Past:" on the line above
   the mention, "used to run chips at @intel" and "left @intel in 2021" still tie.
   So after any re-check, the rows switched on with "bio names @…" as the reason are
   listed for the owner to look over.

**The company's people need no followers (owner, 2026-12-28).** "There could be
important companies where it's growing, people barely even know the CEO." A row whose
label is one of the company's people — chief executive, founder, co-founder, CTO, an
officer (`is_person_label`; not a reporter, not the company's own account, not a
product, not a "former" anything) — has no follower floor. In its place, three things:

- **the profile itself says who it is**: it links the company's site, or its bio gives
  a top role (CEO, CTO, chief …, president, chair, founder) in the same line or
  sentence as the company's name, cashtag or own account, with no "past" word there
  (`says_role`). The label alone is the source map's guess: "Long $MU since 2016",
  "Process engineer at Micron Technology" and "Ask @microntech why my RAM died" all
  name the company and are not its chief executive;
- **the account is at least two years old** (`PERSON_MIN_AGE_DAYS`) — a guard added in
  the build, not asked for by the owner: a fresh account claiming to be a chief
  executive is how a fake starts, and its posts would be read as the company's;
- **the tie to the company**, as for any other row.

X's badge waives all of it. Parody, protected and inactive accounts are refused as
before; a product's account keeps the floor unless it carries the badge. **What stays
open:** somebody who writes "CEO of Micron Technology" on an old account passes, and
so does an employee whose profile links the company's site. Text cannot settle that;
the rows a re-check switches on are listed for the owner.

A role beside the company's short name ("Anthropic CEO") is **not** a tie. It was
tried and reviewed out the same day: "Former CEO of Intel", "CEO at Intel 471", "CEO
of Target Hospitality" and "Growth Strategy President" all read the same, and none of
the three accounts needed it. A chief executive with no badge and no company account
in the bio stays off with the reason, for the owner to switch on by hand.

The floors are unchanged and come first (followers or X's organisation check, parody,
inactive, protected). With no accepted company account there is nothing to tie to, and
the row stays off with its reason. `RULES_DAY` moved to 2026-12-28, so every earlier
verdict is judged once more; a row the owner switched by hand stays the owner's.

**The company's main name (owner, 2026-12-30).** "It should really look up just by the
main name of the company, first word." The market data gives the legal name and the
check knew nothing shorter: for "Cisco Systems" it wanted those two words, and for
"Zscaler Inc", "Tesla Inc" or "Intel Corp" — a one-word name is too loose to match as
text — only the full form with its suffix. So the real @cisco, "Cisco Networking",
"Cisco Meraki" and @zscaler were switched off as "name/bio doesn't name Cisco
Systems / Zscaler Inc". Now the first word of each of the company's names is its
*main name* (`main_names`), and an account is the company's when (`main_name_tie`):

- **it carries X's business check, and the main name is its handle (@cisco) or stands
  in its display name** ("Cisco Networking", "Cisco Meraki"); or
- **without the business check: its handle IS the main name AND its display name
  carries it AND it has 50,000 followers** (`MAIN_NAME_MIN_FOLLOWERS`, ten times the
  ordinary floor).

Reviewed the same day, and tightened to the above. The first draft took the handle
alone ("a handle is one of a kind") and any organisation check. Both were wrong:
nobody else has @toast, but that does not make it Toast Inc's — and the rows come
from a model's list, whose wrong guess for a company's handle is exactly its first
word; and a government check is a ministry or a city, never a company ("Ministry of
Foreign Affairs, ROC (Taiwan)" passed for TSM, "City of Cincinnati" for CINF,
"Deutsche Telekom" for Deutsche Bank). So:

- **never a government check**, and **never the bio**: a bought blue check with "CEO @
  Cisco" in its bio is still no tie — the paragraph above about a role beside a short
  name stands unchanged, and so do its tests;
- **never a first word that is not the company's own** (`EVERYDAY`, about 670 words):
  everyday words ("Strategy", "Target", "Space", "Toast", "Shell", "Circle"), places
  ("Taiwan", "Deutsche", "Hawaiian", "Cincinnati") and given or family names
  ("Johnson", "Morgan", "Charles", "Dave", "Wells"), and any word under four letters
  that is not written as a name. For those companies nothing changes — the full name,
  the cashtag, the company's site or its own account tie them as before, and the owner
  can switch an account on by hand. The list cannot be complete: a word missing from it
  is the gap that remains;
- **such an account is never an anchor** (`MAIN_NAME_WHY` in its mark; `company_anchors`
  and the run's own list both skip it): an anchor lets other accounts in by its badge
  or a mention, and a first word can be another company's.

The floors come first as always (followers or X's organisation check, protected,
parody, inactive). The rule only ever turns a "no" into a "yes", so `RULES_DAY` does
not move. **The list comes before the write:** the admin's re-check has a dry run
(`POST …/x-recheck?dry=true`) that looks the switched-off accounts up, judges them and
writes nothing; it returns what a real run would switch on with the display name, the
badge and the followers each was judged on. That list is read first; the real run that
follows makes no second lookup. After that the 7-day re-check applies as always.

The source-list prompt now asks by name for the founders and for each main product's
own account, with the labels `founder` and `product`. Every X row is a real handle that
is looked up: one that does not exist is rejected as "not found or suspended" — there
are no placeholder sources.

No LLM is asked whether an account is genuine: what an account writes about itself is
the thing an impersonator controls. If genuine accounts are still switched off after
this, the next step is one question to the model about the *row* ("is this the
company's product or one of its key people?") for rows that fail on this one point.

### 18.26 Readiness: the IV floor is the watch-list ranking; the past year is not used (owner, 2026-12-25)

**The gate.** `iv_percentile_floor` (default 40) vetoes a candidate whose options are not
rich enough. It read `iv_percentile_effective`, which was built two ways:

- with fewer than 120 saved days of volatility history: the ticker's IV30/RV20 ranked
  against the other watched tickers today (`cross_sectional_percentile`) — no history;
- with 120 or more: that ranking blended 50/50 with the ticker's percentile against its
  own past year.

No ticker ever reached 120 days (the most on 2026-12-25 was 62), the saved readings are
not consistent enough to rank against (taken from whichever expiry was scored in the last
minutes), and the feature is on a two-month watch that may end in retiring it. So the
second way is removed.

**Now.** `iv_percentile_effective` is the watch-list ranking whenever there is one. The
saved percentile only stands in when there is none — the first sweep after a start, before
the peers' ratios exist — exactly as before. Because no ticker had 120 days, no score
changes today.

- `iv_rank_provisional` (and the card's `iv_rank_provisional_short_history` warning) is
  true only while that stand-in is in use on a short history. Before, it was on every
  card.
- `data_quality.iv_history` is 0.35 whenever the ranking is in use, and no longer rises
  with the length of a history the gate does not read.
- `vol.cross_sectional_blend` is unused. `min_history_days` / `iv_history_days` now only
  rate the stand-in.
- Pages: the gate is named "IV rank floor (vs watch list)".

**The local data file stays** (`market-simmer-prod.duckdb` on the engine). Moving
readiness to Supabase was considered and put off (owner): if readiness is retired the move
is wasted. The file was cleaned once on 2026-12-25 — see `docs/open_items.md`.

### 18.27 A company's own pages are reference, not a fault (owner, 2026-12-25)

**Why.** §18.22 marked every switched-on source nothing reads as a fault. For a company's
own investor-relations and web pages that was the wrong call: no listener reads them and
none is planned, so the "!" sat on every ticker for good and hid the faults that can be
fixed. The owner's rule (a source that is configured and not working shows as a fault)
is about things that are *meant* to work; these are not meant to be read.

**Why they are not read.** A listed company's material news usually goes out on a newswire
and in an SEC filing at the same moment, and those are read (not every one: GlobeNewswire
refuses us, and some foreign companies file no 8-K); the company's page repeats it.
Early or leaked news shows up on X and the news feed, never on the company's own page
first. Most company sites also refuse automated readers (§18.22: 5 of 23 answered).
The owner does not want another listener built unless it would add signals.

**Why they are kept.** The X account check can use them as the company's own website
(§18.25, `x_verify.company_sites`): a profile that links the site is the company's. Not
for a page on a shared host or a site two tickers share — those tie an account to nobody.

**Whose page it is** (`x_verify.is_company_page`, one rule for both the label and the
account check): an investor-relations row, or a web row the source map listed. A web page
added by hand can be anybody's (a trade paper, a blog) and is something the person wants
read, so it stays a `listed` fault and is no longer taken for the company's site (before
this, a profile linking such a page was tied to the ticker). No such row existed in
production on 2026-12-25 (23 investor-relations and 7 web rows, all from the source map).

**What changed.**
- `coverage.py`: new state `reference` for the company's own pages (`REFERENCE_TEXT`),
  with its own text. It is not in `FAULTS`, so it is not on the ticker button, not in the page's
  warning line and not in `not_read`. The ticker summary counts it under `reference`.
  `rss`, `stocktwits` and a hand-added `web` row stay `listed` (a fault): nothing reads
  them and nothing uses them.
- A switched-off page is still `off`; an unwatched ticker's page is `reference` too (it is
  reference whether or not the ticker is watched).
- Adding an investor-relations page by hand still says so at once
  (`coverage.not_read_text`), as a note: "Added. Kept as the company's own website…", not
  "NOT read". The page tells the note from a fault by its first words ("Kept as"; a test
  holds the engine's text to that).
- Page: grey "reference" label; the summary line reads "3 of 9 read live · … · 2 kept for
  reference" and the pages are left out of the "of N".

**Not built.** A button to read a company's page on demand and compare it with the last
copy was discussed and left out: nobody would sit pressing it, and the page seldom holds
anything the wires and filings have not already delivered.

### 18.28 A source can be removed, and a switched-off source is still listed (owner, 2026-12-26)

**Why.** MSTR's automatic list held the company's old account (@microstrategy). The
account check had switched it off; the owner asked why a source known to be wrong can
only be switched off and not deleted, and found no way to remove one on the Listeners
tab.

**A gap found on the way.** The ticker's list was built from the switched-on rows only
(`ticker_detail` read `self.sources`). A source switched off — by hand, or by the X
account check — vanished from the page at the next refresh: it could not be switched
back on there, and the "rejected" label with its reason and "switch it on to follow it
anyway" (§18.25, and the manual) never appeared. So the page could neither undo a
switch nor show a rejection. Both were written and tested at the label level only.

**What changed.**
- `service.py`: `all_sources` = every saved row the owner has not removed, on or off;
  `sources` = the switched-on ones, as before (what is listened to does not change).
  Both are set in one place (`_keep`) from each read. The ticker's list and its coverage
  labels use `_rows_of(t)`: switched-on rows first, then the ones switched off.
- Remove (`POST /simmer/path-a/listen/sources/remove`, admin; "×" on every row, with a
  confirmation):
  - The row is **not** deleted, whoever added it. `upsert_auto_sources` adds whatever
    has no row and never overwrites an existing one, so the existing row is what keeps
    the automatic list from adding the source again; a deleted one it finds would be
    back, switched on, at the next weekly rebuild. That holds for a hand-added source
    too (review: found by the list → removed → added by hand → removed → rebuilt came
    back when hand-added rows were deleted). It is switched off and its note marked
    `[removed <date> by hand]` (`models.removed_mark`, `store.mark_source_removed`); its
    old note stays behind the mark for the record.
  - Switching a removed row (a second tab opened before the removal) answers 404.
  - A wire, SEC filings and the news feed are read for every watched ticker without a
    row (§18.22 `always_read`). Removing or switching off such a row takes it off the
    list and does not stop the feed; the confirmation says so, and `always_read` now
    shows the feed again once its row is off (it left out any wire the ticker had a row
    for, which hid a still-read feed as soon as off rows were listed).
  - A removed row (`SourceRow.removed`) is dropped when the rows are read: it is not
    listed, not listened to, not in `off_x`, and `HandleVerifier.switched_off` skips it,
    so the account check never judges or re-enables it. The source map still sees it
    (it reads the rows itself), so a ticker whose rows were all removed is not rebuilt
    every tick.
  - Undo: add the source again by hand (`upsert_manual_source` overwrites the row and
    its note, so it comes back as the owner's).
- A change saved from the page shows at once (`service.patch_source`, called by the
  switch and remove routes); the next refresh reads the saved rows again.
- Add form: "@" stands before the box for X and StockTwits, and the hint follows the kind
  picked (handle / https://… / SEC company number / wire name). There was no "@" before
  the box earlier; the list has always shown X accounts with one.

**Not changed.** No migration: the mark lives in the row's note. The 90-day clean-up does
not touch `pa_sources`.

### 18.29 Why no signal fires: the replay, and trial rules on the test ledger (owner, 2026-12-26)

Status: the design below was agreed with the reviewer in two rounds (2026-12-26; they
added three causes of the gap, a simpler rule to try, the order of work and the
control). Built: step 1 (the read-only replay) and step 3 (the trial rules, on the
owner's word the same day) — see "as built" at the end. No live rule has changed.

**Goal (owner).** "I want to be able to draw a relationship between volume surge and the
past news, and news now versus possible volume surge later in the direction of the
sentiment of the news." And: do not make options a big qualifier once volume is there.
The point is evidence for the next rule change, not a new signal rule.

**The gap, measured on 2026-12-22 … 24 (309 items, no signal).**
- A signal needs a headline that passes the read (relevant, new, a direction,
  |sentiment| ≥ 0.6, materiality ≥ 0.6, ≤ 15 min old) AND, within `confirm_window_s`
  (300 s), a 1-min bar ≥ 2.5× the volume baseline before the item's own timestamp
  (`session_baseline`: the LOWER of the 20-minute median and the session's median so
  far) with a ≥ 0.4 % move vs the last close before the item; then options (matching side's mid +10 %, its volume
  growth ≥ 1.5× the other side's) or a "big" stock move (5×, 0.8 %, holding).
  Volume first is the same test, then a paid web search must find a public reason.
- 5 headlines passed the read; all 5 ended "stock did not confirm". 6 moves were
  confirmed by stock and options; all 6 ended "no public reason found". 22 more moves
  passed the stock test and were dropped as "too small without options backing" without
  being searched: 12 had the matching side up < 5 %, 5 came before the options open,
  4 cleared +10 % and failed the volume ratio, 1 was between 5 and 10 %.
- **The timestamp is the post's own time**, and we receive it fast (X 4 s, Benzinga
  ~1 min, wires ~2 min). Nothing establishes when the news FIRST became public:
  `is_new` is judged against today's own story lines only, `published_guess` is recorded
  and unused. A post that repeats older news is measured against baselines that already
  contain the market's reaction, and ends "stock did not confirm" — the same words as
  "nobody cared". (The lower-of-two volume baseline limits this for volume; for price it
  stands in full: the reference close is after the move.)
- **A later surge is thrown away because of the earlier headline** (review). `_filter`
  ends a volume item `repeat` ("move already explained by today's story") while a
  material story line in its direction is live — also when that headline itself ended
  `unconfirmed`. So after the 5-minute window comes a dead zone in which a surge in the
  headline's direction is neither the headline's confirmation nor analysed by itself;
  it lasts until the line is spent (≥ ~5 more minutes, longer on an active stock). FRO
  Dec 22 was this: oil headline 12:21 ET (passed, up, unconfirmed), then +0.4 % on 5.1×
  at 12:47, ended `repeat` and never checked.
- **The move straddles the headline** (review; the saved NVDA row). NVDA Dec 22: S&P's
  downgrade was posted on X at 12:05:32 ET and heard 4 s later (passed, down). The fall
  had begun at 12:03 (`first_move_at`; `move_lead_s` 156 — the market was 2½ minutes
  ahead of the post). Every pass of the headline's own check saw the volume (4.04×) and a
  price that, measured from the last close before the headline's minute (134.30), was
  +0.06 … +0.31 % — up, because that close was already near the bottom of the fall. The
  tape's own surge item (−0.8 % over three bars, 4.0×) ended `repeat`. So the closest
  thing to a signal in the three days failed on the reference price alone. Under
  `own_story` this is "a surge already under way when the headline landed": its own case.
- **"No public reason found" means "none in the 30 minutes before the move"** (review).
  `_reason` searches from the move's start − `TAPE_WHY_LOOKBACK_MIN` (30), the prompt
  asks only for news after that and older sources are dropped; our own stored headlines
  are not consulted. Of the 6 such moves, one (SPCX 15:35) had a passing same-direction
  headline of ours 93 minutes earlier; the other five had none that day.
- A one-off test of the paid web search on three of those headlines (2026-12-26, $0.19,
  times not yet checked by hand): TSLA "First Cybercab delivery" (Musk, 12:07 ET) was
  first public at 10:49 ET (the customer's post) and 11:30 ET (Tesla's own account) —
  the stock's biggest minutes were 11:32–11:33; SPCX "recovers Starship" (Benzinga,
  Dec 23 14:01 ET) was about 23 hours old; DE's Farm Bill post was itself the first
  report. So the search can tell the three cases apart; its times are approximate.
- SPCX on Dec 23 shows the other half: a passing headline at 14:01, and confirmed moves
  at 13:10 and 15:35 with no reason found — same day, same direction, never linked.
- What exists already: `grading` on every item records `lead_s`, `first_move_at`
  (looks back only 10 min before the publish time), `stages` (3 min before) and price
  follow-ups to +20 min. None of it is shown in the ticker panel, and nothing links a
  headline to a surge item or the other way round.

**Rule for this design: nothing that happens today changes.** With the settings left as
they are, every item ends exactly as it does now, and no user's paper account sees a
different trade. A would-trade books a paper trade for every user who watches the ticker
(`trader`), and a user who has turned `rq_only` off can have those copied to a live
broker — so a looser rule is never tried there. It is tried on the listeners' own test
ledger (§18.5, owner 2026-12-24), and making it live is a separate owner decision, never
just an edit in a page.

**Order of work.**

**Step 1 — replay the archive (read-only; no change to the live path).** The items are
stored, and `pa_minute_data` keeps each ticker's 1-min bars and option readings for 90
days (bars from 2026-12-23). A script answers, for every stored day:
- for each headline the read found relevant with a direction (passed and weak — the weak
  ones are the comparison group): the surges before and after it, in its direction AND
  against it, with the minutes between; how much of the move was already made when we
  heard it; the FIRST minute the stock test passes, up to 5 / 15 / 30 min (live checks
  every 30 s and stops at the first pass that reaches a tier, so a reading only at the
  end misses moves that passed and faded); the price result measured from that pass
  minute, not from the headline;
- for each surge: the nearest earlier and later such headline, same / opposite direction;
- how many surges were ended `repeat` under an unconfirmed headline, and what they did;
- the "no reason" moves against the same day's stored headlines;
- **the control.** `stock_confirms` takes the biggest bar anywhere since the item and
  the latest close, judged separately, so over 30 minutes it passes far more often by
  chance; a hit rate without a control means nothing.
  - For `window`: EVERY eligible minute (no random draw, so every run gives the same
    answer) of the same ticker, day and session, whose own 30-minute window ends before a
    headline or starts ≥ 60 minutes after one (30 is too soon: the baseline and the price
    still carry the reaction); minutes near a surge are NOT excluded (that would flatter
    the headlines); matched to the time of day (within 60 min), using the ticker's other
    days — marked — when a day has too few. Same first-pass rule; both directions, on
    headline and control minutes alike, comparing (with − against) at headlines with
    (with − against) at controls, which takes out a stock that trended all day. The
    result after the pass is compared too, not only the pass rate. Neighbouring minutes
    overlap: the sample size is ticker-days, and repeated posts of one story count once.
  - For `own_story`: qualifying surges WITH an earlier passing headline against
    qualifying surges WITHOUT one, on what the price did next.
  - For `options`: stock-only passes against the ones the options confirmed.
- **How the replay is kept honest.** It lives in `market/backend/tools/` and calls the
  app's own `stock_confirms` / `detect_surge` / `session_baseline`, with the settings in
  force (printed in the report), so it cannot drift from the live rules. Bars are cut at
  each simulated minute (finished bars only; live also sees the unfinished one, so
  timing can be off by about a minute — said in the report). **First it must reproduce
  the past:** the stored items replayed at 300 s are compared with their saved stock
  step, the match rate is reported and every mismatch explained, before any other number
  is trusted. Selects only — no write, no LLM; reports stay out of git. Option readings
  are only as dense as the archive (about every 10 minutes plus those around news): "no
  reading" is its own answer, never neutral and never a pass.
Surges are found by running `tape.detect_surge` over the bars, not from surge ITEMS (the
ear has a 15-minute cooldown and polls quiet names less often). The first 5 regular
minutes have no baseline: "not judged", never "no surge".

**Step 2 — the numbers go to the owner**, with the bar for going live agreed beforehand:
a minimum number of closed test trades per label, and the result after the spread
against the control. Five headlines in three holiday-week days are too few to tune on.

**Step 3 — build only the trial rule(s) the numbers support.** One change per label, so
their results can be told apart:
- `own_story`: a move qualifies (the live tiers, `strong` / `stock_only`, unchanged) and
  today's story already holds a PASSING headline in the same direction → that headline
  is the reason. No search, no cost, no long follow; the headline's age is recorded so a
  cut-off comes from data. It answers the dead zone and the 30-minute search limit
  directly, and is the simplest of the three. It has to look at the surges `_filter`
  ends as `repeat` today — those get no stock or options check, so the trial runs its
  own beside the filter — and it must check that the headline PASSED (a story line
  exists for weak relevant items too).
- `window`: `confirm_window_s` longer than 300 (the range already allows 1800).
- `options`: `options_min_mid_pct` (10) and `options_volume_ratio` (1.5) become settings
  — today the constants `market.MID_MIN_CHANGE_PCT` / `VOLUME_RATIO`. 0 = not required.
  A fire with options unreadable or without a baseline is recorded as its own case
  (today that is neutral; with 0 required, neutral becomes a trade).
Conditions every trial rule must meet (review):
  a. Its own partition of the test ledger, its own limits and its own totals — the test
     trader has one holder and the same limits (2 per ticker a day, 3 open), so trial
     trades would otherwise block the existing "unexplained" test trades and mix into
     one total.
  b. The veto keeps its own fixed 10 % / 1.5×. `options_contradicts` calls
     `options_confirms` on the other side, so lowering the bar would also lower the bar
     for "the options contradict" (at 0, unchanged premiums with more put than call
     volume would veto an up move).
  c. The live outcome is finished and saved when the live check ends, exactly as now
     (an item the options vetoed twice does not go on to a trial); the trial runs
     separately and never touches `_fires`, the story lines, `outcome` or the counters
     (a trial entry in `_fires` would turn a later live signal into `repeat`).
  d. Trial searches run at priority "low" with their own daily count (`why` runs at
     "breaking", 100 % of the daily cap; the headline read at "normal", 90 %).
  e. A trial adds option reads and test-ledger marks; they run below live confirms in
     the shared broker budget.

**Step 4 — the line in the ticker panel**, if the owner still wants it after seeing the
replay: computed once at the closeout with one save per item (so no extra follow-ups and
no price reads after the window closes), one line on the item's row. No new list.

**B. When did it first come out** (paid search, record only; any time). For a near-miss
headline: one grounded search for the earliest public report (publisher, URL, time).
`first_report_daily` (default 5, 0 = off; ~6 cents each, priority "low"). An approximate
time is kept with its link and marked approximate, left out of any average, and never
used in a decision.

**Decided in review.**
1. Before the options open (premarket, and to 09:33 ET) the stricter "big" rule stays.
2. A late headline with the move already made: no entry rule yet; record how much of the
   move was made.
3. Scope: every relevant-with-direction headline.
4. Surges against the headline's direction are recorded too, or the link looks better
   than it is.

**Step 1 as built (2026-12-26).** `market/backend/tools/path_a_relate.py`, run by hand
(`--since <day> --out <file outside git>`, ~15 s): selects only, plus one market-calendar
read per month in the range for each day's real close (a half day's afternoon is not
regular session). Its report opens with how many passing posts and trading days it rests
on, and proves itself first: on Dec 22–24 the saved stock answers are reproduced 44/44 on
the bars live had, and the volume baseline 43/43 from the archive alone. What it cannot
prove: the minute of a first pass. Limits it prints rather than hides:
- options — live's own saved answer is used where it checked a surge; elsewhere the
  archive's answer is marked approximate, because the archive keeps 3 strikes a side
  where live compares up to 6 (they disagree on 3 of 23 saved checks) and a reading can
  be minutes after the surge;
- one post on several tickers is one event (14 ticker rows were 7 posts), and a window
  the close cuts short is not counted on either side;
- the control's sample size is the windows that do not overlap, not the minutes.

First result, Dec 22–24: 2 passing posts in regular hours with bars — too little to say
anything about any of the three trial rules, for or against. Re-run weekly; step 3 waits.

**Step 3 as built (owner, 2026-12-26: build the trial rules now — waiting a week only
adds replay numbers, and the trials collect what the replay cannot: option prices at the
entry).** `app/path_a/listen/trial.py`; nothing else decides anything.
- **Where it hooks in.** Two calls from the analyst, both after the item is saved:
  `_trials.after_repeat` (a volume move the filter ended `repeat`; the filter now records
  whose story line explained it, `filter.data.explained_by`) and `_trials.after_confirm`
  at the very end of `_confirm_run`. A trial runs as its own task, catches its own
  errors, and writes one thing on the item: a `trial` step (`ok` true = booked, null = no
  trade and why; never false-as-failed except a booking error). Outcome, story lines,
  `_fires`, counters, the item's own cost and verdict are never written.
- **`window`** — a passing headline that ended "stock did not confirm": the same stock
  test, options read, veto and tiers go on once a minute to `trial.window_s` (1800) after
  it was heard. Records the second it passed.
- **`own_story`** — (1) the `repeat` move: the trial runs the live check itself for the
  live window, then needs the explaining headline to have PASSED the read; (2) the move
  that reached a tier and whose search ended "no reason found" / "could not be looked
  up": today's latest passing headline of ours in its direction is the reason. Records
  the headline's age, its outcome, and `underway` (the move began before the headline
  reached us). A headline that itself made a signal is never traded again.
- **`options`** — the stock confirmed, no veto, no tier: the options' backing is not
  required. Instead of a guessed threshold the item records what the options did
  (`read`: confirm / neutral / no reading / no baseline, premium change, volumes), so a
  bar can be chosen from results. A volume move still needs a reason: searched through
  `llm.why_trial` — priority "low", stage `listen_trial_why`, at most
  `trial.search_daily` (5) a day, the same pass rule as live — and the stock test must
  still hold after the search. Not before the options open (the "big" rule stays there).
  **This ledger does not time the rule itself** (review, MEDIUM 3): the rule would enter
  at the first stock pass; a trial starts when the live check ends (up to 5 min later)
  and only if the stock still passes. So every step from the live check carries
  `first_pass_s`, `first_pass_price` (that minute's close), `price_now` and `late_s`,
  and a pass that was gone by the end gets a step of its own (`case` `headline_faded` /
  `move_faded` / `…_vetoed`, `faded: true`, nothing booked; on the `window` step when
  that trial takes the item, since an item has one trial step). The replay prices the
  rule from those; the ledger's own total is the late-entry, survivors-only figure.
- **The review's conditions.** (a) one trader per label over its own partition
  (`listen_trial_<label>`), holder `trial`, so its own limits and totals; (b) the veto is
  `options_contradicts` unchanged, and `market.py` is not touched at all; (c) as above;
  (d) as above, and (review, MEDIUM 2) trial searches go one at a time across all
  tickers (`TieredLLM._trial_sem`), so they hold at most one of the four AI slots the
  live read shares; a search is paid only after `ListenTrader.room` says the ledger could
  take the trade (paper on, the window, the limits); the daily count is in memory, so a
  restart starts it again. (e) (review, MEDIUM 1) trial reads and the trial traders'
  bookings and marks run at priority "trial": budgeted like "core" (they wait their
  turn), but in a lock of their own per ticker in `OptionsWatch.snapshot` — a live
  confirm never waits behind one — and never written to the shared "latest" reading that
  `snapshot_shared` hands to live readers. After its search the `options` trial makes no
  price read of its own: it judges on the tape's bars and records `bar_age_s`.
- **Which headline `own_story` takes.** The story line's own item when that is a
  headline of ours that passed the read; otherwise today's latest passing headline in
  that direction. Never a weak headline, never an earlier volume move's found reason,
  and an options-flow item is never treated as a headline by any trial.
- **A headline still being checked.** `own_story` may book while its headline is
  "pending"; `headline_outcome` is what it was at that moment. The replay joins on
  `headline_id` for the final outcome and leaves out trades whose headline later made a
  signal itself — the page's totals line includes them.
- **Switches.** `trial: {enabled, own_story, options, window_s, search_daily}`, all on by
  default so they collect from the first session; `window_s` ≤ the live window = off.
  A trial runs only where the service wires `on_trial`.
- **Seen on the page.** A "Trial rules" line with each label's setting and its own
  totals, and the item's trial tag beside its other tags in the ticker panel. Nothing in
  any user-facing view (tested).
- **Not built:** B (the first-report search) and any change to a live rule.

**Trial trades as dashboard alerts (owner, 2026-12-26).** `trial_alerts.py`. A booked
trial trade writes one row per admin (`SIMMER_ADMIN_USER_IDS`) into `simmer_alerts`,
state `trial`, `payload.path` `news_trial` — the table the dashboard's feed and its
`ack` already use, so reading, acknowledging (per user) and the "unread only" switch
need no new route. No other user gets a row.
- **Kept apart from the other alerts.** Every statement this module sends names
  `state = trial`; every query the sell-side engine makes on the table names ready / exit
  / overnight (a test reads its source and fails if a state-less one is added). Neither
  side can read, replace or clear the other's rows. The feed route and the ack route are
  untouched.
- **Same ticker again.** The new alert takes the place of the current one (`replaces` +
  `replaced_at`, the feed's own mechanism; history stays in the table) and is unread
  again. Alerts are placed one at a time (a lock), so two trades at the same moment
  still leave one current alert.
- **Never in the booking's way** (review, MEDIUM 2). `alerting(on_trial, alerts)` returns
  the booking's answer at once and writes the alert in a task of its own (`fire_soon`):
  the trial's step and same-move memory never wait for the database, and stopping the
  trial does not stop the alert.
- **Cleared** when the listening day starts: `trial` rows created before today's ET
  midnight. `_apply` asks every step until it has worked; a failed delete is tried again
  after 60 s and its fault stays on the page until a clear succeeds (review, MEDIUM 1).
- **The feed's 50.** The route lists a person's newest 50 alerts of every kind. There is
  at most one current trial alert per listened ticker, cleared daily, so in practice
  they cannot push another alert off the list — accepted, not fetched separately.
- **Page.** `AlertFeed`: a blue "trial" pill, rule · contract · entry, no score, its own
  sound; a click goes to `/listen?ticker=SYM`, which opens that ticker's panel.
- **The list itself (2026-12-27, found with the owner's first sample alert).** The feed
  polled every 45 s on a bare timer, which a browser throttles or freezes in a tab that
  is not in view — so an alert could look as if it needed a reload. It now polls every
  15 s (as the cards do) and refreshes at once on `visibilitychange` → visible. Sound: a
  page that has had no click or key press since it loaded is not allowed to play one;
  the list shows "no sound until you click this page" until it has. Applies to every
  kind of alert in the list; the cues and their rules are unchanged. Checked in a real
  browser: appears in ≤ 16 s, in ~50 ms on return to the tab, each kind plays its own
  cue, ack removes it, a ready alert still opens its dialog, a trial alert opens
  `/listen?ticker=SYM` with that ticker selected.
- **Faults.** A write that fails never touches the booking; it is counted and the
  Listeners page's trial line shows it ("Trial alerts are failing: …", or "no admin user
  is set"). Switch: `trial.alerts` (default on).

**Accuracy note (not a cause of "no signal").** The live stock check reads the minute
bar that is still forming. On 8 of the 44 saved checks the finished bar gives the
opposite answer — 4 live passes that the finished bar fails, 4 the other way — so the
`strong` tier can rest on an unfinished bar, while the "big" rule already uses finished
bars only. It went both ways and nothing shows it blocked a signal. Recorded only; any
change there alters today's behaviour and is the owner's call.

### 18.30 Watch-list first reading, the X connection, and what the sources cost (owner, 2026-12-29)

Four things the owner raised on 2026-12-29, the morning of a network outage.

**Auto-pick = the next available expiry.** `simmer_watcher.choose_expiration` returns the
nearest listed expiry that has not passed and that the DTE window (`dte_min`..`dte_max`)
allows; today's own expiry counts until the day is over, as for a pin. When the window
allows none: the nearest one not yet passed. (Before: the one closest to 30 days.) The
`recommended` mark of `GET /simmer/expirations/{symbol}` is the same function.

Two consequences of a row changing its contract, both handled in the sweep (review
2026-12-29):

- *A contract that still carries an open alert keeps being read.* The exit check and the
  erosion chip only look at the contracts read in a pass, so a user who acted on a
  `ready` alert for the old contract would hear nothing more. `_follow_open_alerts`
  reads `simmer_alerts` (state `ready` / `exit`, not replaced, not expired, not the
  overnight engine's) and analyses each such contract of a swept symbol that this pass
  did not read (`persist=False`, `keep_book=True`, at most `FOLLOW_MAX` = 40).
  `process_alerts(..., followed=)` gives them the exit check and the erosion chip only —
  never a new `ready` alert, never an event; they are never put in `latest_by_key`, so
  they are no card and are not in `/simmer/ready`. It ends when the contract expires.
  Paper and live positions do not depend on these alerts (they close through their own
  loops), so nothing else needed following.
- *The replaced contract does not stay `ready`.* The prune at the end of a sweep keeps,
  for a watched symbol, only: the keys read in the pass, pinned pairs, the stored card a
  closed-market row shows, each auto row's own last key (`state.auto_key`, remembered
  per symbol so a pinned pair of the same symbol can never stand in for it; after a
  restart, the newest unexpired key that is no pinned pair's), and readings made since
  the pass began. `GET /simmer/ready` also skips
  any expired expiration, so a restart (which reloads stored readings before the first
  sweep) cannot publish one.

**First reading at once.** A ticker added or re-pinned during the session
(`POST` / `PATCH /simmer/watchlist`) is read immediately by `simmer_watcher.first_reading`
instead of waiting for the next sweep. It is the on-demand analysis (`persist=False`):
it only fills an empty slot of `state.latest_by_key`, writes no readiness / calibration
row, sends no alert and no event. It reads only a pair the next sweep would read
(`watchlist_union`), and only when `read_state()` is "now" — the one answer to "is a
watched pair being read right now": `closed` · `opening` (before `OPENING_READ`) ·
`setup` · `paused` (sweep switched off) · `now`. `/simmer/status` carries it as
`readiness_reads` (+ `opening_read`), and the row label follows it
(`watchlistFilter.unreadLabel`): "reads at open", "reads at 9:33", "! not reading",
"reading…", or "! not read" when the last try failed. An auto row is read unless its
own pick is already stored (another contract of the symbol — a pin just cleared — is
not its reading). The request waits `FIRST_READING_WAIT_S` (5 s); a slower one finishes
in the background and is dropped after 45 s, which shows on the row as a failed read.

**X refused connection (429).** `listeners/x_stream.py`: X's own short words are kept
(`problem_brief`: title / detail / connection_issue), shown in the health line and logged
once per kind of failure. `rate_wait` decides the wait: "connection limit" (X still
holds our previous connection) → 60 s flat for `CONN_LIMIT_FLAT_TRIES` (10), then
doubling; a rate limit naming `x-rate-limit-reset` with nothing remaining → until that
time + 2 s (min 15 s, ignored when past or beyond 16 min); otherwise 60 s doubling to
960 s as before (the doubling is capped at 2^16, so days of refusals cannot overflow).
The counters and the moment of the next try live on the listener, so a
task restarted by a lease stand-down / retake finishes the wait instead of starting from
zero. Cause on 2026-12-29: a 53-minute DNS outage, four lease flaps, each restarting
the stream; the last refusals were waited out blindly (60+120+240+480 s) after the
network was back. A refused connect is not billed.

**Sources & costs.** `GET /simmer/path-a/listen/costs` (listen admin) → `costs.build`:
one row per source (X, Gemini, OpenRouter, Benzinga, press wires, SEC filings, volume
watch, options flow, repository watch) with `connects_to`, `how`, `pace` (seconds, the
setting name, its allowed range and its default), health state, `credential`
(true / false / null — never a value), and `today_usd` / `since_usd` / `since_day`.
X = `pa_x_usage` rows × X's list prices (today takes the larger of the saved row and
the stream's live count). Model providers = `pa_llm_calls.cost_usd` summed per backend;
calls before today's New York midnight are totalled once per day and kept in memory,
today's are read each time. An unread figure is `null` ("not read"), never 0, and makes
the total `null`.

*Kept for good* (owner, 2026-12-29; migration 0065). `pa_x_usage` is one row per day and
never cleaned up. `pa_llm_calls` is cleaned at 90 days (`pa_roll_off`), so each finished
day's total per provider is written to `pa_cost_days (day, source, usd, calls,
searches)` — New York days, totals only, not in `pa_roll_off`. `service._costs_before`
does it once per ET day, whichever comes first: the costs view being opened, or the
daily clean-up (`_roll_off_history` keeps the days first and does not clean up when
that failed — the clean-up removes the calls the totals are counted from). Only the
calls from the newest kept day on are read (`costs.last_day`), so the read stays one
or two days of calls however many are on file.
`costs.merge_days`: of a kept day and the same day counted again from the calls on
file, the one with more calls wins, so a total never goes down once the clean-up has
cut into a day. A failed read of the kept table makes the figure `null`; a failed
write is tried again at the next request.

*Pace* (owner, 2026-12-29). `POST /simmer/path-a/listen/pace {setting, seconds|null}`
(listen admin) changes how often one polled source is read; `null` removes the page's
value. Allowed settings and ranges are `settings.PACE_RANGES` (volume watch ×3, options
flow, SEC filings, press wires, repository watch); anything else, or a value outside
its range, is refused (422). The values live in the page's own row (section
`path_a_listen_pace`) — the `path_a_listen` row is never written by the page; the pace
row wins. `service._apply_pace` lays it over the settings after every settings read
(`settings.with_pace`) and onto the SEC and wire listeners' `poll_s` (their pace was a
code constant, 60 s, still the default). `refresh_settings` reads the pace row first
and assigns the settings once, with it laid over. A change applies from the source's
next read — a listener finishes the wait it is in — and survives a restart. An
unreadable pace row keeps the last good values and is never overwritten. X and the news
feed are live streams: no pace.

The pace changes only how often a source is read, never what it finds. For the options
flow that needed one change (review 2026-12-29): `detect_flow` scaled each volume delta
to one `flow_poll_s` interval, so a pace changed in mid-session compared new deltas
with a history scaled to the old pace and with a contracts floor meant for the old
interval. Deltas are now scaled to a fixed reference interval (`FLOW_REF_S` = 180 s,
the default pace — nothing changes at the default); `flow_min_contracts` is contracts
per 180 s.

*Last ticker.* The Listeners page keeps the ticker last opened in the browser
(`localStorage` key `simmer_listen_ticker`); on opening the page: a link's `?ticker=`
wins, then the remembered ticker if it is still listened to, then the first
(`listen.firstTicker`).

### 18.31 Trial `weak_reason`: a confirmed move whose reason was found but is below the news bar (owner, 2026-12-29)

Status: the design was reviewed the same day (the reviewer confirmed the diagnosis in
the code and asked for six changes, all in the text below). Built on the owner's word
"At least the trial needs to work so we could measure things" — see "as built" at the
end. No live rule has changed.

**What happened (SPCX, 2026-12-29).** The stock climbed from 153.59 at 10:00 ET to
158.28 by 10:45 (+3.05 %). The volume watch fired at 10:10–10:11 (3.5× volume), the
stock check passed, the options check passed (tier `strong`), and the reason search
found a 9:51 AM article pointing up — rated materiality 0.50 against a bar of 0.60.
`analyst._reason` ended it `fail: "weak"`, the item ended `unconfirmed`, and **nothing
measured it**:

- the "unexplained" test trade books only when the search found nothing
  (`found_nothing`) — here it found something;
- `_confirm_run` handed the trials `searched = "other"`; the `own_story` trial takes
  only `"none"` / `"not_searched"`, the `options` trial only moves that did not qualify.

The same day MRNA's 11:01 move (stock and options confirmed, search found nothing) did
book its test trade. So the best-confirmed kind of move leaves a record when no reason
is found and none when a real but ordinary reason is found.

**The rule to try — one change, one label.**

`weak_reason`: a volume move that reached the tier `strong` (stock AND options
confirmed, the live tests unchanged) and whose search found a reason that points the
way the stock moved but fails `passes` (sentiment or materiality below the news bar) is
booked on its own ledger partition (`listen_trial_weak_reason`).

- **`strong` only is booked.** That is the owner's population ("the engine is
  certain"), it is what the nearest comparison (the "unexplained" ledger) takes, and
  inside one label the per-ticker and open-trade limits are shared, so `stock_only`
  trades would take slots from `strong` ones. A `stock_only` move with a weak reason
  gets the same `trial` step with the same facts and `booked: 0` ("recorded only"); the
  replay can price it from the bars.
- **No new search and no new model call.** The search already ran; the trial uses its
  verdict.
- **The entry is the rule's own**, not a late one: the label cannot be known before the
  search ends. Like every trial it makes no price read of its own: it runs the same
  stock test and options read as the other labels (`Trials._check`, one pass) on the
  bars the tape holds, and records the last bar's time and whether any bar began after
  the live check's last pass (`bars_fresh` — the search started at that pass; a bar
  begun after the search ENDED cannot exist yet, the trial runs the moment it ends).
  When none did, the re-check judged the bars the live check already judged and the
  step says "no newer price since the search" — never "still holds".
- **A move that faded during the search** (the stock no longer passes, or the options
  now contradict) books nothing and gets its own step: `faded: true`, `booked: 0`, the
  same prices.
- **An unrated reason is not a weak one.** `llm.why` turns a MISSING sentiment or
  materiality into 0.0, which would read as "weak". `_reason` now records whether both
  ratings were present; when one was not, the step is `unrated: true`, `booked: 0` —
  an unreadable answer, not this rule's case.
- **Not included** (each would be a different rule, so a different label if ever
  wanted): a reason that points the other way (`fail: "direction"`), a reason that
  points neither way (`fail: "no_direction"`), an answer that could not be read, a
  search that did not run.
- **One per move** (the label's own same-move memory, `same_move_min`), the ledger's
  own limits — as every label.
- **Setting:** `trial.weak_reason` (bool, default on) beside `own_story` / `options`.
- **Alert:** a booked trade raises the same admin-only dashboard trial alert as the
  other labels (`trial_alerts`), linking to the ticker on the Listeners page.
- **Page:** label "weak reason", with its totals beside the other three.

**What is recorded** (the item's `trial` step), so the replay can price the rule and
answer "what if the bar were 0.5" without another run:

| field | what |
|---|---|
| `tier` | `strong` / `stock_only` — what the live check reached |
| `tier_pass_s`, `tier_pass_price` | the LAST entry of the live check's passes: seconds after we heard, that minute's close. A rule that needs no reason at all would enter here, before the search — only these fields can price that |
| `search_s` | how long the search took |
| `price_now`, `last_bar_at`, `bar_age_s`, `bars_fresh`, `recheck` | at the trial |
| `faded`, `stock`, `options` | the re-check: what the stock test and the options read said |
| `sentiment`, `materiality`, `confidence` | the reason's ratings (both numbers, whichever failed) |
| `min_sentiment`, `min_materiality`, `failed` | the bars in force and which tests failed |
| `gist`, `sources` | the reason and its source URLs with their publish times |
| `headline_id` | our own passing headline of the day in that direction, if any |
| `test_trade_of`, `trial_of` | an "unexplained" test trade or another label's trade on the same move |
| booking | contract, entry, quantity, or why not |

`_reason` is the only live-path code touched, and only to WRITE more on the step it
already writes (`rating`, `gist`, `unrated`); nothing it returns or decides changes.

**What stays exactly as it is.** The live rule (a volume move is a signal only with a
reason that passes the news bar), the item's outcome (`unconfirmed`), the story lines
(`_reason` adds none on "weak"), the would-trade memory (`_fires`), the "unexplained"
test ledger and its conditions, every other label, the options veto. The §18.29 safety
conditions a–e apply unchanged; (d) does not arise because no search is made.

**Why its own label and not the "unexplained" ledger.** That ledger answers one
question — what does "needs a public reason" keep out when there is NO reason. A move
with a weak reason is a different population. Mixing them would make both unreadable.

**What it is for, and what it is not.** The owner is leaning toward a second kind of
signal: a move the engine is sure about that does not need strong news. This label
adds one more slice of that population. It does NOT complete it: not covered are a
reason pointing neither way, a reason against the move, a search that did not run, an
unreadable answer, and `stock_only` moves. The ledgers also overlap — a `strong` move
with nothing found AND an earlier headline of ours books in both `unexplained` and
`own_story` — so their totals cannot be added. And they do not enter alike:
`unexplained` books right after the search with no re-check, `weak_reason` drops moves
that faded. **So the comparison is made by the replay, from the tier pass, not from
ledger totals.**

**The replay tool.** `tools/path_a_relate.py` does not read `trial` steps today.
Pricing this label (entry at `tier_pass_price` and at the booking, the same exits,
against the control) is a change to that tool, to be made before the first evaluation.

**The bar, agreed before the numbers are judged (§18.29 step 2: "agreed beforehand")
— accepted by the owner 2026-12-29 (evening), who also decided that the judging is
to be automatic (§18.35). The review then showed that this bar is passed by a rule
with no edge 43 % of the time; a stricter one is put to the owner in §18.35, and until
they choose, this one is only the count the replay prints.** Like the three earlier labels the
rule runs on the test ledger meanwhile (owner, same day: "at least the trial needs to
work so we could measure things"). Nothing is promoted on fewer than **30 moves with a closed
test trade** across the two ledgers (this label and `unexplained`), one move counted
once: a move can book in both (`unexplained` on its first item, `weak_reason` on a
repeat — they do not block each other), and then its FIRST closed trade counts. The
average result and the share profitable are after the spread AND the fees, from the
ledger's saved net result (`detail.net_usd` over the premium paid — not
`realised_pct`, which leaves the fees out; a closed trade with no saved net result is
listed and not counted); the replay's stock move from the tier pass is shown beside them, it is
not the count. It becomes a signal type of its own only
if those trades show a positive average result after costs AND at least half of them
were profitable; below either it stays a test and is judged again 30 moves later
(§18.35: who judges, when, and what "live" means). The replay prints that number last in its section 5 ("The bar: N of 30 moves
with a closed test trade"): it reads the two test ledgers, joins each trade to its
move by item id (one spelling — the items table returns a dashed uuid, a trade carries
the bare hex), and lists each counted trade with the stock's move beside it. Ledgers
not read: said, never a zero, and the rest of the report still prints. A closed trade
in these ledgers that matches no counted move is named. First reading 2026-12-29:
3 of 30. The page's ledger totals ("net", "won", "average") use the same net result
since the same change (`trader.summarize_trades` / `net_result`); before it they were
the figures before fees.

**Not in this change — open owner decisions, each a separate rule:**

1. *Re-check during the 15-minute pause.* After the volume watch fires on a ticker it
   skips that ticker for `TAPE_COOLDOWN_MIN` (15). SPCX fired at 10:10; 10:14–10:19,
   when the move grew, was not looked at. A re-check there would have LOOKED again —
   it would probably have found the same article and the same rating; SPCX was not
   lost to the pause.
2. *Slow climb.* The trigger needs one 1-minute bar at ≥ 2.5× volume. SPCX rose
   steadily from 10:00 with no such bar until 10:10 — 11 minutes late. A trigger on
   the move and volume summed over several minutes would see it.
3. *The first ten minutes after the open.* The baseline is the previous 20 minutes
   and needs 5 regular bars; MRNA's +3.9 % in the first ten minutes had nothing to be
   compared with.

**As built.** `trader.TRIAL_LABELS` + `weak_reason`; `settings.TrialSettings.weak_reason`;
`analyst._reason` records `rating` / `gist` / `unrated` on the verdict step and
`_confirm_run` hands the trials `searched = "weak"`; `trial.Trials._weak_reason`;
`listen.ts` label "weak reason". No migration (`pa_paper_trades.account_key` has no
check).

**Added the same day (commit after `f4fec67`).**

- *The replay tool* now has the section this rule needs (`tools/path_a_relate.py`,
  section 5, `trial_section` / `tier_pass_at` / `no_news_kind` / `move_booked`): what
  each trial rule recorded (items looked at, booked, same move again, faded, failed),
  and for every confirmed move with no passing reason the stock's move in its
  direction at +15 / +30 minutes from the tier pass — and, for a weak reason, from when
  the trial ran, so the cost of the search is one column beside the other. One MOVE is
  one row: a later item of the same ticker and direction within `same_move_min` is
  printed beside it as a repeat, not counted (the window runs from the move's latest
  booked item, as live's does, else from its first). The case comes from what the search said
  (`found_nothing`, or the weak_reason step), never from whether a ledger was on;
  "booked" is counted apart and is not "closed" — the bar's closed trades are read
  from the ledgers. A weak-reason move stored before the rule existed is a case of its
  own ("no trial step; rating not saved"). Selects only, as before. First reading,
  2026-12-23 … 29: one weak-reason move (SPCX, +1.10 % / +1.76 % from the tier pass)
  against a handful of "no reason" moves around zero — an anecdote, not a rate.
- *A trial that breaks says so on the item* (`Trials._guard`): the step reads
  "<ErrorType>: the trial check failed" with `fault`, `booked: 0` — all labels. Before,
  only a log line remained and the item looked as if no rule had looked at the move.
  The error's type only, never its text. Nothing else on the item moves; if even the
  step cannot be written the item stays as live left it.

### 18.32 What is pending for a ticker: the owner's note and the morning lookup (owner, 2026-12-29)

Status: **STAGE 1 BUILT (2026-12-29)** — the note box and the lookup; stage 2 is
DESIGN, not built. Revised after two reviews (stage 1 found sound; stage 2
changed as marked). **Owner's go-ahead for stage 1, 2026-12-29 (evening): build both the
note box and the morning lookup** ("either way, if input comes in on a particular
ticker, it will try to find the narrative and sentiment and watch for that"); a note
lives until its event date has passed, else 5 trading days. The three points at the
end were put to the owner the same evening and stand as written.

*As built (stage 1).* `listen/pending.py` (`PendingWatch`), migration
`0067_pa_pending.sql`, `research.fetch_text`, settings section `pending`, admin routes
`POST …/listen/pending/note` and `…/pending/remove`, the block "What's pending" in the
ticker panel. Points where the build is more exact than the text below:

- The supervisor starts `PendingWatch.tick()` in a task of its own while the engine
  holds the lease. At any hour it reads the table once (so the page shows the notes
  in the evening); the check — the only model call — runs inside the window alone, one
  a minute, notes before lookups.
- `status` is stored as `unchecked` / `confirmed` / `not found` / `nothing` /
  `failed` / `dismissed`; "passed" is not stored — a row past `expires` is simply no
  longer shown.
- *Remove* (review, MEDIUM): a note is deleted; a story the lookup found is KEPT as
  `dismissed` (hidden). Its row is also the record that the lookup ran — deleting it
  made the ticker "never looked up", one paid search per removal — and a later lookup
  that finds the same event (same kind and date; undated: same kind and words) writes
  it as `dismissed` again. One removed row hides AT MOST ONE found event: of those
  with its kind and date, the one whose telling words are most like it, and none
  below a likeness of 0.6 (the share of the shorter one's words found in the other;
  known and left: "Shareholder vote on merger" still hides "Shareholder vote on share
  increase" when only the second is found — 2 of 3 words — while a higher bar would
  bring back every reworded story).
  The ticker, the company's own words and common words do not count — two different
  events on one date are two stories (review: removing "Cogent merger vote" hid
  "Cogent share offering closes"). A removed story the search does
  not find again keeps its row until it expires, so it is still removed next time.
- *A table that cannot be read is a fault* (review, MEDIUM): health `down` with the
  reason, the panel says "Not working: …" in red and hides the note box; tried again
  every minute. Never shown as "not looked up yet".
- *The page text is stripped in one linear pass* (review, MEDIUM): the two regexes
  first used took 17–30 s on a 200 KB page of unclosed tags, on the event loop, where
  the 10 s limit cannot stop them. A timed test holds each hostile shape under 1 s.
  The head is not dropped as a block: its scripts, styles and templates are dropped
  like any others and its title is kept — so a page that leaves `</head>` out reads,
  and a script holding the text "<body" cannot leak its code (the first fix special-
  cased `<body` and did leak). An end tag is matched on a whole name, and letters
  are lowered A–Z only, so the scan never shifts on a character whose lower case is
  longer.
- *Whose turn*: the due ticker that waited longest (never looked up, then the oldest
  lookup) — by name, late tickers starved once 12 early ones had something near.
- A note whose check failed still counts as due (the clock mark, and the daily lookup).
- One load at a time: a note saved while the table is first being read waits for it.
- A removed note's words stay in its recorded prompt (`pa_llm_calls`, admin only)
  until that row's 90-day clean-up; a linked page's text also goes to Gemini — both
  said in the manual, the second under the box.
- A lookup REPLACES the ticker's lookup rows: the new rows are written first, the old
  ones deleted after, so a failed write leaves what was found. A failed lookup keeps
  the stories already found and adds a `failed` record (the fault on the panel).
- A result that cannot be saved is remembered in memory as a failed lookup, so it is
  retried by the failed-check rule (10 minutes apart, 3 a day) and not searched again
  every minute while the database is down.
- The day's counts are rebuilt from the rows after a restart (each row's `checked_at`
  and `tries` — a lookup that succeeded on its third try counts three), so a restart
  neither searches again nor resets the caps. Known limit: a note checked and then
  removed is not counted after a restart.
- A found date that is already past, or more than 400 days ahead, is dropped (the
  story is kept, undated). Proposed sources are cleaned by the same handle rules the
  source list uses; only X accounts and wires are proposed, at most 4 a story.
- No edit route: a changed note is removed and written again.
- The costs view totals by provider, not by stage: these searches are inside its
  Gemini figure. The stage `listen_pending` is on each row of `pa_llm_calls`, and the
  overview's `pending` block carries the day's counts and cost.
- The Gemini key is on Google's paid tier — confirmed by the owner, 2026-12-29
  (it cannot be read from the key itself).

**The gap (COGT and MSTR, 2026-12-29).** COGT was added to the watch list because an FDA
decision was due the next day. Nothing in the system knew that: the source map answers
*where* a company's news is published (accounts, wires — found when a ticker is added,
refreshed every `source_map_days`), never *what is coming up*. The listeners hear only
what is published while they listen; the reason search looks 30 minutes back
(`TAPE_WHY_LOOKBACK_MIN`), keeps only sources published inside that window, and is
told "do not cite older background articles". So a stock that moves because of a known
date, or of news from yesterday evening, is judged with no context — and ends "no
reason found" or "reason too weak".

Owner: "if I heard something going to happen for a company … then I can type that in a
text box and feed the narrative for the day for the ticker … pointing to a source doesn't
have to be mandatory because I might just know the topic and the event … if I have, I
will drop a URL, but if I don't, still it should be able to find that out." And, agreed
the same day: build both ways in — the note, and a lookup the engine makes by itself.

**One thing, two ways in.** A *pending story* is a short, dated fact about a ticker
that is expected to matter and has not played out: "FDA decision on X due Dec 30",
"Q4 results Jan 14 after the close", "share sale announced Dec 28, closes this week".

1. *The note* (admin, Listeners page, the ticker's panel — "What I know"): free text,
   ≤ 500 characters, an optional date, an optional URL. Saved at once, shown at once as
   "your note — not checked yet".
2. *The morning lookup*: for a watched ticker, one web search asking what is scheduled
   **this week** — earnings date, regulatory decision, vote, court date, lock-up or
   offering, a deal's closing. Run when a ticker is first listened to, then once at the
   start of every week (and again after `pending.lookup_days`, default 7 = the weekly
   one only), and DAILY for a ticker that has a pending story dated within the next
   `pending.near_days` (default 5) — so the cost follows the calendar, not the size of
   the watch list.

   **This week only (owner, 2026-12-30).** The first version asked for "the next 60
   days" and stored whatever came back: on 2026-12-30 the table held 29 lookup stories,
   2 dated in the week, 16 after it (mid-January, February) and 11 with no date. Owner:
   "That list is annoyingly long … I see all this mid-January, late January, February,
   mid-February … has no value. We don't want to spend money and energy on those. And
   if the LLM search itself doesn't return that, you can filter out from the result
   set … Let's always focus on current week, no matter what date or day of the week we
   are in." So:
   - *The week* is today to its Sunday in New York (`pending.week_end`); the prompt
     names both days and says to leave out anything later and anything with no date.
   - *The filter does not trust the prompt*: of what the search returns, an event is
     stored only when it has a date and that date is no later than Sunday. Nothing left
     → the lookup's record is `nothing` ("nothing scheduled this week").
   - *A new week is a new lookup*: last week's answer says nothing about this one, so a
     ticker is due again on the first listening day of a week whatever
     `pending.lookup_days` says. On a Friday the lookup covers Friday to Sunday; Monday's
     7:00 AM lookup covers the new week.
   - *What was already stored* is not deleted (a ticker's lookup rows are also the
     record that the lookup ran — deleting them would buy 12 searches at once): a
     stored lookup story dated after the week or undated is out of scope
     (`pending.in_scope`) — not shown, not counted as near, no clock mark — and is
     replaced by the next lookup. The panel then says "nothing scheduled this week".
   - *A note is the owner's own*: it is kept and shown whatever its date, with or
     without one, by the lifetime rule below.

**The check.** Both end in the same search-and-extract (`llm.grounded_json`, priority
"low", stage `listen_pending`): for a note, "is this true, when, what exactly is
expected, where will the outcome be published"; for the lookup, "what is scheduled or
pending". Stored as one row of `pa_pending`:

| field | what |
|---|---|
| `ticker`, `origin` | `note` / `lookup` |
| `text` | the note exactly as typed (note); empty for a lookup |
| `written_by` | the admin who wrote the note |
| `summary` | ≤ 30 words, what the check found |
| `owner_date` | the date the owner typed, if any — it WINS |
| `found_date`, `found_time` | what the search found; shown beside the owner's when they differ, never instead of it |
| `kind` | earnings / regulatory / legal / corporate action / product / other |
| `status` | `unchecked` · `confirmed` · `not found` (the search found nothing to support the note — it is KEPT and shown as such; the owner knows things the web does not yet) · `nothing` (a lookup that found nothing scheduled: the record that it ran) · `failed` (with its reason) · `passed` |
| `sources` | URLs with publisher and publish time, as stored at check time; the owner's URL first if given, marked "read" or "could not be read: <reason>" |
| `expires` | see below |

- *Lifetime (owner: "until its event date passes", else 5 trading days).* A dated
  story expires at the close of the first trading day AFTER its date — one day longer
  than the owner's words, because a result published after the close is traded the
  next morning; **to be told to the owner**. With no date: 5 trading days after it was
  added. The date used is `owner_date` when there is one; a found date never shortens
  a note.
- A note is never rewritten by the check: `text` stays as typed; the check adds beside
  it. An edited note is a new check (it counts against the day's note checks).
- *Not paid twice.* The row itself is the record of the last lookup per ticker —
  including `nothing` and `failed` — so a restart reads it and does not search again.
  A failed or refused check is a fault on the ticker's panel with its reason (owner:
  what is not working shows as a fault), retried at most twice that day.
- *Spread.* Lookups run one ticker a minute from 7:00 AM ET, not all at once.
- Outside the listening window nothing is searched (the standing rule: no model call
  outside the window). A note typed in the evening is saved and shown as "not checked
  yet — checks at 7:00 AM ET".

**The owner's URL — a new guarded reader.** The reader the source checks use returns a
page's publish time only, never its text. Reading a note's URL needs a text reader
(`research.fetch_text`, new) behind the SAME guard, with no way round it:
`check_url_shape` → `resolve_public` → the pinned address, re-checked on every
redirect hop (at most 3), http(s) only, ≤ 200 KB read, 10 s in all. User agent, in the
form already used and never a browser's: `Mozilla/5.0 (compatible; PathA-NoteCheck/1.0)`.
The text is stripped to plain text, cut to 4,000 characters and passed to the check
fenced as DATA (`prompts.fence`, with `DATA_NOTE`). A page that cannot be read (refused,
too large, not public, a login wall) is recorded and shown as "could not be read:
<reason>"; the check then runs on the note's words alone.

**Where the note's words go.** The note and the web summary leave the building only in
calls made with the Gemini key (the paid provider the reads already use — **to be
verified before the page says so**: that the key is on Google's paid tier, whose terms
on the use of submitted text differ from the unpaid one's). They are
never put in a prompt sent through OpenRouter — its free providers run with
`data_collection: "allow"` (still an open owner question). Under the box the page
says so in one line: "Your note is sent to Google's Gemini to be checked." In every
prompt the note and the summary are fenced as data.

**Stage 1 — know it and show it. No read anywhere changes.**

1. *The page* (admin Listeners page only): the ticker's story block shows its live
   pending stories above today's lines — "pending: FDA decision due Dec 30 (your note,
   confirmed, 2 sources)" — and the ticker row gains a hollow clock mark when
   something is due today or tomorrow. A lookup that found nothing shows "checked
   Dec 29: nothing scheduled this week"; one that found something, "looked up Dec 29,
   this week only".
2. *Sources*: where the check names an account or wire that is not on the ticker's
   source list, it is PROPOSED on the panel ("add") — never added by itself: an X
   account costs per post, and the account check still applies.

Stage 1 makes no signal, changes no prompt of the live path, and writes nothing a
customer route returns: `pa_pending` has RLS on and no policy (service role only),
every route checks the admin token, and no field of it is joined into an item.

**Stage 2 — measure it: a recorded second read, never the live one** (review, HIGH).
The first draft gave the pending stories to the live reason search and the live
headline read. That is not "context only": an older article accepted as the cause, or
a materiality nudged over the bar, is a new way to a live signal. So the live prompts
stay byte-for-byte as they are, and:

- For an item of a ticker with a live pending story, when the live path has finished
  and did NOT pass — a headline the read found weak, or a tier-reaching volume move
  whose search ended `none` or `weak` — the item is read again, recorded only (LLM
  priority "low", as `why_trial`; "trial" is the market-data read priority, not this).
  Comparing tickers with and without a pending event would measure nothing, because
  those tickers differ; and comparing the live read with one later read would not
  isolate the context either — the live read may have come from another model
  (OpenRouter is the fallback when Gemini fails), and any second call varies by
  itself. So:
  - *headline*: TWO recorded reads on the same Gemini model, one without and one with
    the pending context; those two are compared, not the live read.
  - *reason search*: one recorded search with the context. It runs later than live's
    and can find an article that was not out yet, so the record says what a pass rests
    on — a source inside the window (`rests_on: "fresh"`, not an effect of the pending
    story) or the older pending one (`rests_on: "pending"`). Code decides it from the
    URL; only the second is counted as the pending story's effect.
  - *caps of their own*: `pending.reads_daily` (default 30) for the second headline
    reads and `pending.searches_daily` (default 3) for the second reason searches.
    They do not draw on `trial.search_daily`: that would take searches from the
    `own_story` trial and change what it measures.
- The second read's whole answer — direction, ratings, gist, sources, which pending
  rows it was given (`pending_ids`), and whether any was `not found` (then
  `pending_unconfirmed: true`, logged apart) — is stored ONLY in the item's `trial`
  step data. It never touches the item's `verdict`, `outcome`, story lines or
  `_fires`. This matters twice: the live result cannot move, and the customer News
  tab returns `verdict.gist` — a gist written with the owner's note in the prompt
  must never be there. **Test required:** a note holding a marker word; after the
  second read no customer route's body contains the word.
- If the second read passes the SAME bar (`analyst.passes`) and the stock and options
  tests hold, it is booked under a trial label of its own, `pending`
  (`listen_trial_pending`), with the same alert as the other trials.
- *An older article as the cause — decided by code, not by the model.* In the second
  reason search only, a source published before the window is kept when its URL is
  one already stored on a live pending row of that ticker (set at check time; same
  host, path AND query, with known tracking parameters such as `utm_*`, `fbclid`,
  `gclid` removed — two articles that differ only by a query id are two articles) and
  it is at most `pending.max_age_days` (default 7) old. Nothing else
  older than the window is kept; the model saying an article is about the pending
  story is not enough.
- *"Moving ahead of the event" with no article at all*: recorded with a `fail` value
  of its own, `pending` — never a pass, and never `weak` (that would mix two
  populations in the `weak_reason` ledger).

Going live with any of it is a later owner decision on the `pending` ledger's numbers,
and would need a rule of its own for the gist customers see.

**Cost and limits.** One grounded search is about 3–9 cents. `pending.daily` caps the
day's lookups (default 12 → at most about $1.08 of the $5 default daily cap);
`pending.note_checks_daily` caps note checks (default 10); live notes per ticker are
capped (`pending.notes_per_ticker`, default 5). All inside the listeners' daily model
budget, under their own stage so the costs view shows them.

**Storage.** New table `pa_pending` (migration): RLS on, no policy. Removed by the
90-day clean-up after it has expired.

**To tell the owner before building.** (1) The extra day of lifetime after an event
date. (2) Stage 1 shows and proposes; the engine's reads only start using a pending
story as a recorded second opinion in stage 2, on the test ledger. (3) A note's words
go to Gemini.

### 18.33 Test records are kept, a check that did not trade is not a "trial", and a silent listener mails the admin (owner, 2026-12-29)

Three small things the owner decided the same evening. Built.

**1. The test ledgers' record is kept for good.** Owner: "make sure these records stay
in database … so we can come back and reanalyze what happened to those test signals."
The 90-day clean-up removed every closed `pa_paper_trades` row, every
`pa_listen_items` row and every `pa_minute_data` row past 90 days — the trades a rule
is judged on, the items that explain them and the bars they are replayed on.
Migration `0066_keep_test_records.sql`:

- `pa_roll_off` (replaced): the same deletes, except (a) trades of the test ledgers —
  `account_key` = `listen_test` or `listen_trial_<label>` (`pa_is_test_ledger`); no
  user's paper account is one of these — and (b) items that carry a step named `test`
  or `trial`, booked or not: "looked, no trade" is part of the record.
- `pa_minute_roll_off(p_before)` (new): the minute archive's clean-up, except a
  ticker-day on which a test-ledger trade was opened (about 50 KB a row, a few a week).
  `MinuteArchive.roll_off` calls it instead of a plain delete. There is no fallback to
  a plain delete — that would remove the kept days: a call that fails, or a database
  without the function, deletes nothing, shows as the archive's error, and is tried
  again at the next closeout.
- The rule lives in the database functions, so no caller can clean these rows up by
  passing other arguments. Model calls, grades and day reports are cleaned up as
  before: the trial step already holds the rating, the gist and the sources (§18.31).
- *Not kept:* the minute data of a ticker-day on which a test or trial rule looked and
  booked nothing. Its item stays for good, its bars go after 90 days, and the replay
  then lists such a move without prices. Keeping those too would be about ten rows a
  day (0.5 MB a day, some 180 MB a year) for moves no rule traded; the booked ones are
  a few rows a week. Changed by adding one clause to `pa_minute_roll_off`.
- Checked on a throwaway Postgres by the reviewer (2026-12-29): kept and deleted rows
  as listed above, a second run deletes nothing, `anon` / `authenticated` cannot
  execute the functions.
- Re-analysis is a dated open item (`docs/open_items.md`): the first one when the bar's
  30 moves are reached or on 2027-01-29, whichever is first.

**2. Only a trade that was taken is called a trial.** Owner: "if faded and no trade,
then why it's even a trial?" A trial is a move that was solid on price and options and
lacked only the news to back it. A spike that passed for a moment and fell back
(COGT, 2026-12-29: "passed at 1 s, then faded") is a log entry of the `options`
label's check, not a play. The item's tag (`listen.ts::itemTrial`) now reads
`trial (<rule>) @ $x` only when a trade was booked; otherwise `faded · no trade`
(step data `faded`), `test check failed` (step data `fault`) or `no trade`. The step,
its data and the plain line beside the boxes are unchanged; no stored text changes.

**3. A listener that hears nothing mails the admin.** On 2026-12-29 Alpaca refused the
news key and it was noticed 75 minutes later, by eye. Owner: "source down, it can go
to the admin alert." (This replaces the earlier "no email needed on that for now".)
`ListenService._source_notice`, on the supervisor tick, inside the listening window,
on the engine that owns the listeners:

- states mailed: `key_rejected`, `no_key`, `no_credit` at once (they need a person);
  `down` only once the listener has not been `up` for 5 minutes
  (`SOURCE_DOWN_GRACE_S`; a reconnect is routine, and a reconnect attempt —
  `starting` — does not restart the count). `off` and `closed` are not faults.
- one email per listener and fault per New York day (a key refused, back, refused
  again is one mail); a mail that did not go out is tried again after 10 minutes.
- subject "Simmer news: the X listener is down" / "… had its key rejected" / "… has no
  key" / "… is out of credit"; the body carries the reason shown on the pill (never a
  key), what stops (nothing from that source is heard) and what to do. Sent like the
  budget mail (§18.30): the operator's inbox, its own task, never holds a tick.
- *The two polled listeners could not show a fault at all* (review 2026-12-29): the
  volume watch and the options flow set `up` at the start of every cycle whatever
  their reads did, so a full data outage left a green pill and no mail; and a
  rate-limited volume watch went `down` / `up` in turn, each `up` restarting the five
  minutes. Now (`listeners/base.py::ReadWatch`) each is `down` — "no read has succeeded
  for N min (<error type>)" — once every read has failed for 3 minutes
  (`READS_DOWN_AFTER_S`) with none succeeding in between, and after a rate-limit pause
  it is not `up` again until a read succeeds. A read skipped by the shared budget
  counts neither way; one ticker failing while others are read is not an outage.
- A restart mails a standing fault again: the "mailed today" marks are in memory. Left
  so on purpose — after a restart the fault is news again.
- Not covered: the repo watch, the market desk and the AI pill (the budget has its own
  mail); a listener that is `up` and merely quiet (the coverage line shows that).

### 18.34 The volume watch looks again when a move keeps growing inside its pause (owner, 2026-12-29)

Status: BUILT 2026-12-29 after review (the owner asked for it: "do 1"). Code:
`listeners/tape.py` (`pause_recheck`, `_emit_hit`), setting `pause_recheck`.

**The gap (SPCX, 2026-12-29).** The watch made an item at 10:11, the first minute the
move stood out (stored bars; an earlier claim that a "slow climb" trigger would have
been sooner was measured and withdrawn — every variant fired later). The stock did not
hold its 0.4 % in the live check's window and the item ended `unconfirmed`. The real
acceleration came at 10:14–10:19 — inside the 15 minutes during which the watch makes
no further item for that ticker (`TAPE_COOLDOWN_MIN`), so nothing looked at it.

**The rule.** Inside a ticker's pause, ONE more item is made when a finished bar

- is a surge by the same two tests as any first item (`detect_surge`: volume ≥
  `volume_surge_x` × the baseline AND the 3-bar move ≥ `move_min_pct`),
- points the same way as the item that started the pause,
- began at least 3 minutes after that item's bar (`PAUSE_RECHECK_GAP_MIN`), and
- closed at least `move_min_pct` further that way than that item's bar closed.

At most one per pause; the pause is not restarted — it still ends 15 minutes after
the first item, so a ticker can make at most two items in any 15 minutes instead of
one. Switch: `pause_recheck` (settings row `path_a_listen`; default on; anything
but a boolean reads as off with a warning).

**What the second item is.** An ordinary tape item on the ordinary path: the same
filter, stock and options tests, reason search, trials and test trade, and the same
"one per move" rules (`same_move_min`: a move that already booked a signal, a test
trade or a trial trade does not book again). Its headline says what it is ("SPCX
+1.2% on 4.1× volume — still rising, +0.8% since 10:11"; "still falling" for a move
down) and its data carries `recheck_of` (the first item's key), `grown_pct` and
`since_first_min`. On the customer News tab it is one more volume-spike row, worded
like the first.

**"One per move" had to be made true first** (review 2026-12-29, MEDIUM). Items are
checked in tasks of their own, and both the test trade (`analyst._test_trade`) and a
trial trade (`Trials._book`) looked for an earlier trade of the move, awaited the
booking, and only then recorded it. The 15-minute pause had kept two items of one
move apart; a second item 3 minutes after the first can be in flight with it, and
both booked (probe: 2 test trades, 2 trial trades). Both now record the claim BEFORE
the booking is awaited and give it back if nothing booked or the task is cancelled —
as the signal path always did (`_fires`). Tested with two in flight.

**Measured before proposing it** (read-only, the stored minute bars of 2026-12-23 …
12-29, 61 ticker-days, 09:35–15:40): the rule would have made 9 second items (0.15 per
ticker-day). The stock 30 minutes later, in the move's direction: 6 of the 7 with a
later price were further that way, median +0.58 % — against 35 of 75 and a median of
−0.05 % for first items. SPCX (second item at 10:15, then +0.81 % / +1.25 % at +15 /
+30 minutes) is the case the rule was made from, so without it: 8 second items, 5 of
the 6 with a later price, median +0.57 %. The one loser is the largest (MRNA 12-23,
−1.74 %). Nine cases in five days is an anecdote, not a rate; the weekly replay prints
these items like any other, so the count grows by itself.

**What it costs.** At most one more reason search (the paid, web-grounded one) per
second item that passes the price tests — under the same daily budgets as today; no
new call type, no new market read (the bars are already held).

**What does not change.** The first item, the two thresholds, the pause length, the
opening minutes (the first ten minutes after the open have too thin a baseline to
judge — looked at again once two weeks of bars exist), the overnight engine.

### 18.35 A test rule that passes its bar becomes a signal by itself (owner, 2026-12-29)

Status: ALL THREE PARTS BUILT (2026-12-29/30) — (a) counts, records and shows; (b)
makes the origin `move` exist and keeps it away from every broker; (c) is the
`move_signal` step that books the paper trade while the rule is live. What the code
does, and where it differs from the design text, is in "As built, part (a)", "(b)" and
"(c)" at the end of this section — where they differ, the "as built" notes are right.
Owner decisions in force (2026-12-29): a promoted signal stays paper-only until real
money is separately approved ("yes to all"); the bar is two blocks of 30 moves in a
row; a promoted signal goes to **everyone, from the first signal** (section 5) — no
admin-only phase. Nothing can be promoted before 60 counted moves from at least 20
trading days exist (5 moves on 2026-12-29), so the step books nothing for weeks: until
then it adds no step, no row and no change to any page.

**The decision.** Owner: "It has to be automated. Because if we do interactive, what's
the use of the intelligence?" The judging is automatic and the admin is told the result
— it is not put to the owner as a question each time.

**What is judged.** One rule: *a move the stock and the options both confirmed, with
no strong news behind it* — the two cases the bar already counts together: no reason
found (ledger `listen_test`) and a reason found but rated too minor
(`listen_trial_weak_reason`). The other three trial labels are not part of this and
stay tests.

**1. The item itself does not change — the signal is added beside it** (review
MEDIUM 2). The first revision turned the item's outcome into `would_trade`. That
outcome has ten readers, and one of them is the readiness board: `readiness_feed`
counts every `would_trade` as material at double weight and fires the one-time burst
alert, so a promotion would have moved customers' readiness scores and alert emails.
Instead, exactly as the trials already work:

- the item ends as it does today — outcome `unconfirmed`, the same verdict, the same
  steps. Nothing that reads an item sees a difference;
- a promoted rule adds one step, `move_signal`, after the item's result is final, and
  that step books the paper trade (section 4). It sends no alert — see "As built,
  part (c)".

What each reader of `would_trade` does with a promoted move — nothing, by
construction, because the outcome is not `would_trade`:

| reader | with a promoted move |
|---|---|
| `readiness_feed` (score, burst alert) | does not count it. A confirmed move never moves a readiness score. |
| `grading` (the day report) | graded as the `unconfirmed` item it is; booked signals are counted on a line of their own (`move_signals`) |
| `public_api` (customer News tab) | nothing while the rule is not promoted — the payload is the same with and without the step. While it is promoted: section 5 |
| `public_path` (customer decision path) | the same: nothing while the rule is not promoted; section 5 while it is |
| `trader.book` (news paper trades) | not called. A method of its own books with origin `move` (section 2) |
| `trial` / the test ledger | as today — which also keeps the measured series going (section 4) |
| closeout summary | counted as `unconfirmed`, and on a line of its own |

**2. Paper only — by a list of what is copied** (owner: yes; review: the right shape).
A listener signal books ordinary rows in the users' paper accounts, and
`simmer_live._copies` copies those to the REAL broker for a user whose live account is
set up and tested, has "RQ tickers only" off, while live orders are on. (An earlier
draft said the listeners place no broker order; that was wrong, and the owner was told
so.) Therefore:

- a promoted move books with an origin of its own, `move` — never `watchlist`;
- `_copies` changes from "everything that is not RQ" to a list: `rq` (the credit
  spread, as today) and `watchlist` (as today, unless "RQ tickers only"). Every other
  origin is NOT copied — `move`, any origin added later, and **a row with no origin**
  (today a missing origin is read as `rq`; review LOW 3). Tests: one per origin, an
  unknown one, a missing one, and that what is copied today is unchanged. To be
  checked in the build: every row `_enter` reads comes from the table, whose column
  is `not null default 'rq'`, so no real RQ row is without it;
- whether a `move` signal may ever place real orders is a separate, explicit owner
  decision on its own paper numbers. Until then no setting turns it on. The owner is
  told in one line when this part ships; it is reviewed as real-money code.

Changes outside the listeners, all additive:

- `simmer_paper.ORIGINS` gains `move`; `path_a/paper.py` keeps `ORIGIN = "watchlist"`
  for news trades and the new booking passes `move` explicitly.
- *The origin check, and why 0056 must change too* (review MEDIUM 1).
  `tools/db_push.py` runs every migration file on every push and stops at the first
  failure; `0056` drops the origin check and adds it again as `('rq', 'watchlist')`.
  With one `move` row in the table that statement fails and nothing after it runs;
  and between 0056 and a later file a `move` insert would be refused. So the list is
  changed in `0056` itself AND in the new migration (same list in both, so the order
  of the two does not matter). Test: a full `db-push` re-run against a database that
  holds a `move` row.
- The page (review LOW 2): `simmer/ui/src/lib/paper.ts` (the `origin` type, the
  source filter — a `move` row is today filtered as an RQ trade and missing under the
  news filter — and `ORIGIN_LABEL`), `live.ts`. A `move` row is listed with the news
  trades, labelled "confirmed move · paper only".
- `simmer_live_orders`: no `move` row ever reaches it — and since the review of part
  (b) the table itself refuses one (a check on its `origin`, migration 0069).

*Rollback* (review MEDIUM 6). An engine image older than this part copies every
non-RQ origin. So: the part that can book a `move` trade (section 8, c) is switched
on only when every container that can run `simmer_live` runs an image with the
`_copies` list; from then on no rollback image older than that is kept or used; and
`promotion.hold` is switched on before any rollback. The deploy notes say so, and the
old `before-*` tags are removed at that point.

**3. The bar** (owner: two blocks of 30 — yes; review MEDIUM 3).

- A *move* is counted once: its first closed test trade, the result after the spread
  and fees, in percent of the premium paid (exactly as the replay counts today; the
  counting moves from `tools/path_a_relate.py` into one function both use).
- A *block* is counted moves in the order they closed. It is **complete** as soon as
  it has at least 30 moves from at least **10 different trading days and 8 different
  tickers**; until then it goes on filling. A complete block **passes** when its
  average result is above zero and at least half of its moves were profitable.
  *(Changed in the review of part (a), 2026-12-29 — MEDIUM.* The earlier text closed a
  block at exactly 30 moves and failed it when those came from fewer than 10 days.
  Above about three counted moves a day 30 moves never span 10 days, so a busy rule
  failed every block however good it was — the reviewer's run of a rule that wins
  80 % of the time: promoted 100 % of the time at 2.5 moves a day, 25 % at 3.5, 0 % at
  5 — and each such "failure" raised the required number for good. Too concentrated
  now means "not complete yet", never "failed". So a block may hold more than 30
  moves when they come fast (told to the owner, who said "two blocks of
  30"). The simulated figures below were run with blocks of exactly 30. A longer block
  is judged on more moves, which helps tell a losing rule from a good one — but not a
  rule with **no edge**: its block stays near a coin flip at any length (review). Measured on the
  built rule (2026-12-29; trades of +30 % / −30 %, 12 tickers, 130 trading days, 100
  to 300 runs a cell): a rule that wins 80 % of the time is promoted in 100 % of runs
  at 2.5, 3.5, 5 and 8 moves a day, with no failed block. A rule with **no edge** is
  promoted at some time in 32 % of runs at 2.5 moves a day and 52 % at 5 a day — a
  busier rule completes more blocks in the same days (14 against 10), so it gets more
  tries; and a block with an odd number of moves cannot tie at zero, which this
  two-outcome model otherwise counts as a fail. Real results are not two-valued, so
  read "about one in three to one in two over half a year", not the second digit.
  That is the reason it stays paper-only and has the early stop.)
- The rule is **promoted when the required number of blocks in a row pass** — two to
  begin with, the later ones made only of moves closed after the earlier verdict.
- **Every failed block, and every pull-back, raises that number by one, up to four.**
  This is the answer to "the rule keeps trying": with a plain restart a rule with no
  edge is promoted sooner or later. Measured (6,000 simulated rules each, trades of
  +30 % / −30 % — five real closed trades are too few to know the true spread, so this
  is the shape, not a forecast), promoted at some time by move:

| a rule that … | plain restart: 60 / 120 / 180 / 360 | one more block after each fail: 60 / 120 / 180 / 360 |
|---|---|---|
| loses 6 % a trade | 1 / 3 / 4 / 9 % | 1 / 1 / 1 / 1 % |
| loses 3 % a trade | 5 / 13 / 21 / 40 % | 5 / 6 / 6 / 7 % |
| has no edge | 19 / 39 / 55 / 82 % | 17 / 22 / 25 / 34 % |
| makes 3 % a trade | 42 / 71 / 86 / 99 % | 41 / 51 / 59 / 77 % |
| makes 6 % a trade | 68 / 92 / 98 / 100 % | 69 / 78 / 88 / 97 % |

  (Also tried: asking that the whole record so far be positive as well — it adds
  almost nothing once the step-up is there. The reviewer's own run of 8,000 rules
  gives the same figures within a point, and one more: over 360 moves a no-edge rule
  is LIVE for about 4 % of them with the step-up against 14 % with a plain restart; a
  rule that makes 6 % a trade, 44 % against 56 %. The cost of the step-up is that a
  good rule is also promoted later: by move 120, 78 % instead of 92 %.) So "a rule with no edge is promoted about
  one time in five" is true at move 60 only; over a year of moves it is about one in
  three with the step-up, and four in five without it. **To be told to the owner**,
  with the reason promotion is paper-only and pulled back early.
- Verdicts are given only when a block is complete, at the day's closeout, after the
  test trades are closed — never "the first day the average is positive".

**4. What a promoted rule does, and when it stops.**

- *The signal.* After a qualifying item's result is final, the `move_signal` step
  books one debit paper trade (origin `move`, one contract, the same contract choice
  and exits as a test trade — the default stop and take profit, for every user) in
  every account of section 5. **No alert is sent** (review of the design, MEDIUM 1:
  the listeners' news trades send customers no alert either; a customer alert for
  listeners' trades would be a new feature of its own). The trade and its row on the
  News tab say *confirmed move* — never "unconfirmed". (`move_signal` is added to
  `StepName` and to the step order in `models.py`.)
- *Only a move that is being measured is signalled* (review LOW 1). The step runs
  only when the item's test or `weak_reason` trade was actually booked. If the test
  ledger refuses it (its own limit, no quote), there is no signal either — otherwise
  the signals and the series the bar counts would drift apart, and such a move would
  never count toward a block or the early stop.
- *News wins.* A confirmed move does not enter `_fires`: a real news signal on the
  same move within `same_move_min` is still a signal, not a "repeat". It has limits
  of its own (2 per ticker a day, 3 open at once) and takes no slot from the news
  signals' limits.
- *One per move* (review LOW 1). Because it is outside `_fires`, it has a guard of
  its own: one `move_signal` per ticker and direction per `same_move_min`, claimed
  before the booking is awaited (as the test trade does) — so the volume watch's
  second look inside its pause cannot signal the same move twice.
- *The measurement goes on.* The item is still `unconfirmed`, so the test trade and
  the `weak_reason` trial book exactly as before; the bar goes on counting those, and
  the further blocks and the early stop are judged on the same series as before.
- *Further blocks.* Every block of 30 after promotion is judged by the same bar. A
  failed block → test-only from the next trading day, and one more block is asked for.
- *Block numbers only go up* (review LOW 3). A promotion does not cut a block: the
  block being filled goes on. A pull-back by the early stop ends the block being
  filled where it stands — it is recorded as failed with the moves it has — and the
  next counted move starts a new block. The number of blocks required never comes
  down again (review LOW 5): a rule that needed three keeps needing three.
- *A rule promoted again goes to everyone again* (owner's decision, section 5 — the
  earlier "admin only again" is gone with the admin-only phase).
- *Open trades run to their exits* (review LOW 2). On a pull-back, a hold or a fault
  no NEW `move` trade is booked; the ones open are managed to their normal exits
  (stop, target, time, the flatten before the close) by the same pass that manages
  every paper trade. Nothing is closed early because of the verdict and nothing is
  left unmanaged: the managing pass does not depend on the rule being live.
- *The early stop.* At a closeout where the moves **opened** since promotion (review
  LOW 4: by the time the trade opened, not closed) number 10 or more and average
  −10 % or worse, the rule goes back to test-only from the next trading day. Measured
  over the first 30 moves after promotion: it stops 60 % of rules that lose 6 % a
  trade, 42 % of those that lose 3 %, 27 % of those with no edge, and wrongly stops
  8 % of rules that make 6 % (16 % of those that make 3 %); at −15 % it wrongly stops
  2 % but catches only 29 % of the −6 % rules. The level is this design's choice, not
  a number the owner was asked for: `promotion.stop_avg_pct` (−10) and
  `promotion.stop_min_moves` (10) — told to the owner as changeable.
- *It fails to test-only* (review MEDIUM 4). The rule is live only while ALL of these
  hold, asked again at each item that could be signalled (never remembered from an
  earlier answer; the count itself runs at every start and every 30 minutes):
  `pa_promotions` was read and its last row for the rule says live; the settings
  section parsed (a malformed `promotion.*` is "hold", with a warning); the count of
  the LAST trading day's closeout ran (review LOW 4 — it is checked in the morning,
  so it means the day before; a closeout missed because the engine was down is caught
  up at the next start, before the listening day opens: the count is made from the
  stored trades, for every trading day since the last recorded one, in order, so one
  missed evening is one late verdict and not a standing fault); and both series are
  booking — the test ledger
  (`paper_test_unexplained`) and the `weak_reason` trial are switched on and their
  ledgers are not in a fault state. If any fails the rule is test-only and the
  Listeners page shows it as a fault with its reason (owner: not working shows as a
  fault). Without this, switching the test ledger off would leave a live rule that no
  block and no early stop could ever judge again.
- *Records.* Each verdict, promotion and going back is one row of a new table
  `pa_promotions` (rule, block number, what happened, count, average, share
  profitable, days, tickers, blocks now required, the day, the reason; kept for good;
  RLS on, no policy), **unique on (rule, block number)** so a closeout that runs twice
  cannot judge twice. A pull-back by the early stop uses the SAME key: it is the row
  of the block it ends (the next block number, marked `cut`, with the moves that
  block had — possibly none) — one row and one email, and the number of blocks
  required goes up once for it, not once for the pull-back and again for the block
  (review nit; an earlier draft gave it a key of (rule, the day)). And one admin
  email with those numbers — the "tell me"; nothing waits for an answer.

**5. Who receives a promoted signal — DECIDED: everyone, from the first signal**
(owner, 2026-12-29, late: "Yeah, it should go for everybody then, not just me.").
The proposal was an admin-only first phase until the next block passed; the owner
chose against it. So:

- *Who.* From the first signal after promotion, a `move` paper trade is booked for
  **every account that takes the listeners' paper trades for that ticker** — the same
  users a news paper trade on that ticker is booked for (the ticker on their
  watchlist, their paper account on). There is no admin-only phase and no per-user
  switch in this design.
- *What that means, said to the owner in one line:* a rule that passed its bar by
  luck (section 3: about one in three to one in two over half a year for a rule with
  no edge) puts paper trades into every such user's paper results at once. What
  stands against it is unchanged — it is paper only, the early stop pulls it back at
  10 or more moves averaging −10 % or worse, every later block is judged, and
  `promotion.hold` stops it by hand.
- *A rule promoted again* (after a pull-back or a failed block) goes to everyone
  again — there is no "admin first" to return to. (This replaces review LOW 5 of the
  second revision.)

*The News tab is one payload for everyone.* `public_api` returns the same rows to
every user, cached 15 s per symbol — never per-user rows. And most of these moves
have no row there today: a volume move with no reason found has no gist, so it is
counted, not listed. Therefore, from the first promoted signal:

- the shared payload lists the move, the same for all users, in words true for both
  halves of the rule (the first revision's "no headline found" is false for a move
  with minor news): "Confirmed move — the stock and the options both confirmed a
  sharp move; no news strong enough to explain it was found." No thresholds, no test
  numbers, no model names, nothing of the test ledger or the bar. The row says a
  paper trade was booked, with its contract and entry (the same for everyone); whose
  account holds one is shown only in that user's own paper account;
- **while the rule is NOT promoted (today, and after any pull-back), nothing on the
  customer side changes**: the News payload and the customer decision path are
  byte-identical with and without the `move_signal` step in the code — a test holds
  that. **A row follows its own booked `move_signal` step, never the rule's state
  now** (review LOW 1): a move that was listed while the rule was live stays listed
  for that day, and a day with no booked `move_signal` reads as it did before;
- on the trade and its News row, always: **"Paper only — not sent to your broker."** A
  customer with live orders on and "RQ tickers only" off would otherwise expect a
  broker copy. The brokerage settings no longer say "Live copies every paper trade":
  they say which trades are copied, and that confirmed-move trades are paper only.

Admin, Listeners page: the rule's state (test-only · n blocks of m passed · live ·
pulled back, each with the day and reason), the counts of the block being filled,
the last verdicts, and any fault of section 4.

**6. The owner's hand.** `promotion.auto` (default on) — off: verdicts are recorded
and mailed, nothing goes live. `promotion.hold` — on: test-only whatever the verdict.
`promotion.stop_avg_pct`, `promotion.stop_min_moves`. All in the listeners' settings
row; a value that cannot be read is "hold".

**7. Told to the owner / to tell.** Told: paper only; two blocks; the early stop at
10 moves and −10 %; that keeping it paper-only needs one change in the live-copy
code; the step-up after a failed block and the luck figures of section 3; that the
early-stop level is changeable; that a block may hold more than 30 moves; that the
live-copy code changed (part b shipped 2026-12-29); what "everyone from the first
signal" means for a rule promoted by luck (section 5). To tell with part (c): a
confirmed-move trade sends no alert to anyone (as the news trades send customers
none), and every user gets the default stop and take profit on it (25 % / 40 %), not
their own news-trade exits — both changeable.

**8. Order of work, each part reviewed by itself.**

- (a) the counting function shared with the replay, the verdict at closeout,
  `pa_promotions`, the admin view, the email, the fail-to-test-only checks. Records
  and shows; nothing can go live.
- (b) origin `move`: the `_copies` list with its tests (real-money code),
  `simmer_paper.ORIGINS`, the origin check in 0056 and the new migration with the
  re-run test, the page's origin handling, the rollback rule. Nothing books yet.
- (c) the `move_signal` step: its guard, limits, booking and wording — and
  switched on only as the rollback rule allows.

**Not decided here.** Whether a `move` signal may ever use real money; position size
beyond one contract; whether the other three labels get bars of their own.

**As built, part (a)** (2026-12-29). `app/path_a/listen/promotion.py`, table
`pa_promotions` (migration 0068), settings section `promotion`.

- *One count.* `moves_of` / `counted_moves` / `net_pct` / `first_closed` live in
  `promotion.py`; `tools/path_a_relate.py` imports them, so the weekly replay's "N of
  30" and the engine's verdict are the same numbers by construction. The count is
  made **from the trades alone**: a move is the two test ledgers' trades of one ticker
  and direction opened within `same_move_min` of the move's latest trade. (Before, the
  replay counted from the items and joined the trades to them; a closed trade whose
  item could not be joined was left out and only reported. Now it counts — the ledger
  is the rule — and the replay says when it could not show the stock's move beside
  it.) On the trades stored on 2026-12-29 both give 5 of 30, average +2.8 %, 2 of 5
  profitable.
- *When.* `PromotionWatch.tick()` runs from the engine's step while it holds the
  lease: every 30 minutes and at once when a day settles (10 minutes after that day's
  close, from the market calendar — a half day's early close included). It reads the
  database only — no model, no market data — so it runs at any hour, and a start
  after a missed evening judges every day since the last recorded row, in order.
- *A day with a test trade still open is not judged* (it would change which trade of
  a move counts): the days before it are judged, and the Listeners page says which
  day is waiting.
- *The state is the last row.* Each row carries, after its event: blocks required,
  passing blocks in a row, test or passed-its-bar, the promotion day and the last
  move it consumed. Nothing else is stored; a restart reads the rows.
- *Events:* `passed`, `failed`, `promoted`, `pulled_back`. A promoted rule whose
  block fails is `failed` (test-only, one more block asked for). `pulled_back` is the
  early stop: the block being filled ends there, `cut`, failed, with the moves it has.
- *A block is complete, then judged* (`complete_len`, `judge`): the shortest run of
  unconsumed moves with at least 30 moves, 10 trading days and 8 tickers; the row's
  `n` is 30 or more (fewer only on a `cut` row). The Listeners page shows all three
  counts for the block being filled ("34 moves, 7 of 10 trading days, 9 tickers").
- *Settings that cannot be read never judge on a default.* With the listeners'
  settings not read at all, nothing is judged (the window that makes a move is a
  setting). With only the `promotion` section unreadable, blocks are judged and **no
  early stop is** — its level would be the default, and a pull-back is kept for good;
  it is judged at the next run with readable settings, as a late verdict.
- *`same_move_min`* decides which trades are one move. Changing it regroups the
  stored trades: moves already consumed by a recorded block are not judged again, so
  only the block being filled can change.
- *A ledger that cannot be counted is a fault.* `ListenTrader.health()` now says
  `ledger` ("ok", "unread" — not tried yet —, "failed") and `unsaved` (trades whose
  ledger save keeps failing). A failed read, or an unsaved trade, of the test ledger
  or the weak-reason trial shows on the bar's line as a fault: that move is missing
  from the count. **While either ledger has an unsaved trade, no verdict is recorded
  at all** (review, LOW): such a trade is saved later with its real closing time, and
  behind the last move a block consumed it would never count. Which day it belongs
  to is not in the database, so every day waits — a late verdict, not a different
  one. (The number is read before the trades and again after, so a trade saved
  during the read still holds that run.) Known limit: an unsaved trade lives in the
  engine's memory only — a restart before it is saved loses it from the count for
  good; the ledger's own retry is what keeps that window short.
- *Also shown:* a verdict email that could not be sent (it is tried again at each
  run); the number of moves closed with no saved result (in no count). More than
  20,000 stored rows is a fault, never a count of the oldest rows only.
- *A read that fails records nothing*; an insert that is refused (already judged, or
  the write failed) stops the run and shows as "not counted since …" until a later
  run completes the day.
- *The email* is sent once per row (`mailed_at`); a send that fails is tried again at
  the next run; a sent mail whose mark could not be saved is not sent again by that
  process (after a restart it could be sent once more).
- *The admin view* is the overview's `promotion` block and one line on the Listeners
  page: the block being filled ("block 1: 5 of 30 moves, 2 of 10 trading days, 4 of 8
  tickers"), passing blocks in a row
  against the number required, the last verdict, and — in red, first — any fault:
  the record or the trades unreadable; a malformed `promotion.*` setting (held); the
  test ledger or the weak-reason trial switched off, not running or unreadable; a day
  waiting on an open test trade; a day not counted; the count not having run for an
  hour. `effective` is "live" only with no fault, `promotion.auto` on and
  `promotion.hold` off. Since part (c) the `move_signal` step asks for exactly this
  value at each item; `signals` says "paper" when it is live and "off" otherwise.
- *It cannot book or alert:* the module imports nothing of the application; it is
  given a database client, the settings, the admin's inbox and the market calendar.
  A test holds that.
- *Not in part (a):* the signal itself (part c; the owner's answer — everyone, from
  the first signal — came after part (a) was built); the day report's and the closeout summary's own lines for promoted
  moves (part c — there are none before it).

**As built, part (b)** (2026-12-29). Reviewed as real-money code. Nothing in it books.

- *`simmer_live._copies` is a list of what is copied.* `rq` → the credit spread only;
  `watchlist` → credit or debit when "RQ tickers only" is off; anything else → not
  copied: `move`, an origin added later, a wrong spelling, and a row with no origin.
  For the rows that exist today the answer is the same as before, case by case
  (test: every origin × credit/debit × the three states of "RQ tickers only").
  `_enter` reads its rows with `select *` from `simmer_paper_trades`, whose `origin`
  is `not null default 'rq'`, so no real row is without one. The function reads no
  setting: there is no switch that turns a live copy of a `move` trade on.
- *The one behaviour that changes on purpose:* a row with NO origin was read as `rq`
  (its credit spread would have been copied); now it is not copied. No such row can
  come from the table. The test helper that builds paper rows now sets `origin: "rq"`
  as the table does.
- *`simmer_paper.ORIGINS`* = `rq`, `watchlist`, `move`; `open_trade` accepts `move`
  (and still refuses `rq` and anything else). Part (c)'s book is its one caller. A
  `move` row has its own one-open-position slot per name, as every origin has; the
  pass that closes non-overnight trades at 15:55 and settles expired ones
  (`wind_down_others`, `origin neq.rq`) covers it without a change — so a `move`
  trade can never be left unmanaged, whatever the rule's state.
- *The table's check* is the same three-value list in `0056` and in the new `0069`.
- *An older fault of the same kind, found in the review and fixed here:* `0050` drops
  the STRUCTURE check and adds it again with the four spreads only; the single-leg
  `buy_call` / `buy_put` came in `0056`. Because `db-push` re-runs every file and
  stops at the first failure, the first single-leg row in `simmer_paper_trades` —
  that is, the first news trade ever booked in a user's paper account, not only a
  `move` — would have stopped every later push at `0050`. Production had no such row
  on 2026-12-29 (checked), which is why the pushes so far went through. `0050` now
  holds the final six-value list. **The rule for migrations from now on:** every copy
  of a check that more than one file adds holds the FINAL list; a test parses all
  migrations and fails otherwise, and holds the lists equal to the code's
  (`ORIGINS`, the structures). The reviewer ran all 69 files twice on a throwaway
  Postgres with news and `move` single-leg rows present.
- *A second lock, in the database* (review): `simmer_live_orders.origin` gets a check
  — `rq` or `watchlist` only (`0069`). `_open` writes the order's row before it sends
  anything and sends nothing when the write is refused, so even an engine image from
  before the `_copies` list cannot turn a `move` paper trade into a broker order
  (reviewer's run with the old rule: 1 order without the check, 0 with it).
  Production's live orders held no other origin on 2026-12-29 (checked).
- *The page* (`paper.ts`): a `move` row is listed with the news trades under every
  filter (before, it would have been filtered as an overnight trade and missing under
  "News"), tagged "Confirmed move · paper only". `live.ts` is unchanged: no `move`
  row ever reaches a live order.
- *For part (c), found here:* the brokerage settings said "Live copies every paper
  trade" when "RQ tickers only" is off — true then, false with the first `move`
  trade. Reworded in (c).
- **The rollback rule, in force from the day part (c) is switched on** — now the
  second line of defence behind the database check above, and kept: an engine
  image older than this part copies every non-RQ origin, so without that check it
  would send a `move` paper trade to a broker. Therefore (1) part (c) is switched on only when every
  container that can run `simmer_live` runs an image that has this list; (2) at that
  moment every older `edgelane-backend:before-*` / `a2-*` tag is removed, and none
  older is ever used for a rollback; (3) `promotion.hold` is switched on BEFORE any
  rollback. Until the rule is live no `move` row can be written.

**As built, part (c)** (2026-12-30). The step, its book, and how it is told.

- *The step* (`TickerAnalyst._move_signal`). Called from two places only: after a test
  trade was booked (`_test_trade`, the "no reason found" half) and after a
  `weak_reason` trial trade was booked (`Trials._book`, the "reason too minor" half)
  — so only a move that is being measured can be signalled; a refused test or trial
  trade means the rule is not even asked. No other trial label reaches it. It asks
  `move_live()` and, when that says no, does NOTHING: no step, no write. The item's
  outcome, counters and the signals' own memory (`_fires`) are never touched.
- *`move_live()`* (the service) is the `effective` value of part (a), read fresh at
  each call: the last recorded row says live, `promotion.auto` on, `promotion.hold`
  off, and no fault — including a new one: the confirmed-move book not running or
  its stored trades unreadable ("no signal can be booked"). Anything that cannot be
  read is "no".
- *One per move.* Its own memory (`_move_fires`): one signal per ticker and direction
  per `same_move_min`, claimed before the booking is awaited and given back when
  nothing was booked or the booking was cancelled. This is what keeps the two halves
  of the rule (a test trade's item and a weak-reason item of the same move) from
  booking twice. Cleared at the day's start with the other memories.
- *The book* (`build_move_trader`): the news paper trader's own code — the same entry
  (one contract at the ask, the same contract choice), booking window and exits loop —
  over its own partition of `pa_paper_trades`, `listen_move`. So its limits (2 per
  ticker a day, 3 open at once, per user) are its own and take nothing from the news
  trades'; and it is NOT one of the two ledgers the bar counts — the bar goes on
  counting the test trade and the trial trade, which are booked exactly as before.
  It books for the users a news trade on the ticker is booked for (ticker on the
  watchlist, paper on), writing `origin = move` into their paper accounts —
  `PaperAccount` takes the origin as a parameter of the book (review LOW 3; the news
  book still writes `watchlist`, a test holds it). A user can hold a `move` trade and
  a news trade on the same ticker: the paper account's one-open-position rule is per
  origin.
- *Exits: the measured ones, for everyone* (review of the design, MEDIUM 3). The bar
  was measured with the default stop and take profit (25 % / 40 % of the premium), so
  every user's confirmed-move trade uses those — the book reads the users' paper
  on/off flag only, never their news-trade exits. Told on the brokerage settings
  ("always use 25% / 40%, whatever is set here, and are paper only") and in the
  Performance tab's notes ("These are not breaking-news trades…").
- *Its exits loop runs whenever the lease is held*, like the other books' — whether
  the rule is live, held, pulled back or in a fault state: open trades run to their
  stop, target or the flatten before the close. Listening switched off stops new
  entries only.
- *No alert* (review of the design, MEDIUM 1): nothing is written to `simmer_alerts`
  for a confirmed-move trade — not for customers (the news trades send them none
  either) and no new one for the admin (the admin's existing trial alert for a
  weak-reason trade is unchanged). The verdict emails of part (a) stay.
- *The News tab* (review of the design, MEDIUM 2). A row with a BOOKED `move_signal`
  step (`public_api.move_paper`) is listed under "Earlier today" with its own words
  ("Confirmed move — the stock and the options both confirmed a sharp move; no news
  strong enough to explain it was found."), its paper trade (contract and entry), the
  outcome word "Paper trade", and a decision path whose trade node is passed and says
  "Paper only — not sent to your broker." — nothing in it reads "not confirmed" or
  "no trade", for either half of the rule, and the minor news a weak-reason search
  found is not shown. It leaves the count of plain volume spikes. It is not news: it
  is never `latest`, never in `items`, never makes `has_news` true (so it lights no
  News dot) and never changes the day's news signal; it does count in
  `paper_booked_n`. A step that booked nothing (refused, or the move already had
  one) changes nothing: such a day's payload is byte for byte what it was (tests).
- *The Listeners page:* the item shows the step ("confirmed move: paper ×n @ $x", or
  why not); the bar's line says what follows from the state ("each new confirmed
  move is a paper trade for every watching user (paper only)" / "no new paper trade
  is booked"); a line with the book's own results appears once it holds a trade; the
  overview has `move_paper`.
- *The day report and the closeout summary:* `move_signals` — booked, not booked,
  same move — on a line of their own; the items they sit on are counted as the
  `unconfirmed` items they are.
- *The verdict email* now says what a passed rule does (and how to stop it by hand:
  `promotion.hold`). The email of a passed block that leaves **one** more block to
  pass also names what must be done before that block can pass — every backend
  container on a current image, the older engine image tags removed — because the
  rule has no switch of its own and that to-do would otherwise rest on memory
  (review of part c).
- *A refusal of this book says "confirmed-move trades"*, not "news trades"
  ("limit reached: 3 confirmed-move trades open") — `TraderDeps.noun`; the other
  books' wording is unchanged.
- *No switch of its own.* Deploying this part books nothing: the rule is test-only
  until two blocks pass (at least 60 moves from at least 20 trading days). Before
  that day the rollback rule of part (b) must be met — every container that can run
  `simmer_live` on an image that has the `_copies` list, older image tags removed —
  and the database's own check (0069) holds in any case: no image can write a `move`
  live order.

### 18.36 A ticker's day survives a restart on the page, and Today's story shows what a move's decision rested on (owner, 2026-12-30)

**What the owner saw.** ANT, 2026-12-30: a trial alert fired at 10:33 ET; the ticker's
panel showed two rows, each ending "the reason found is too weak", and on the left
"Today's story: nothing new today". Owner: "what decision is talking about based on what
finding? If there was a decision made, that has to be told what was it based on … How
come the finding is empty and we are deciding based on that also firing trial alert?"

**What had happened.** The move (−0.75% on 3.7× volume, puts confirming) had a reason:
one article, published 10:18, rated materiality 0.50 against a bar of 0.60. So no signal;
the `weak_reason` test rule (§18.31) booked a test put and alerted. Two things hid that:

1. *A reason found behind a move is a story line only when it counts.* `_why` adds the
   line after `passes()`; a reason rated too minor, or pointing against the move, is
   written on the row's `verdict` step (`data.gist`, `data.rating`, `data.sources`,
   `data.fail` = `weak` / `direction` / `no_direction`) and nowhere else.
2. *The engine had been restarted twice that morning.* An analyst starts empty; the
   panel read the analyst's rows and fell back to the stored rows only while it had
   none — so the first item heard after a restart hid the morning's three rows. The
   morning's story line was in `pa_ticker_state` (a restart never shortens that row)
   and no page read it.

**Built — display only; no read, prompt, rule or signal changes.**

- *The day's rows* (`ListenService.day_items`): the analyst's rows, and the rows stored
  today that it does not hold; the analyst's wins for the same id; newest first. With
  nothing in memory — right after a restart, after the evening's reset, a ticker with
  no analyst — the store is the whole answer and is read on every look. Otherwise the
  last read serves for 60 s (`STORED_ITEMS_HOLD_S`), so a polled panel does not read the
  database each time and nothing shown is older than a minute; the held rows are
  dropped at the day's reset and when a ticker's analyst is dropped. A read that fails
  is tried again on the next look and is never taken for "none". (First version, found
  in review: read once a day and kept — a pane opened at 09:00 then showed only that
  morning's rows after the evening's reset.)
- *The day's story* (`ListenService.day_story`, `ticker_state.day_story`): the
  analyst's own lines, and before them the lines the saved row holds that the analyst
  does not track — heard before a restart, before the evening's reset, or before the
  ticker was taken off the list and put back. Such a line is marked `carried` and is
  never `live`: nobody measures its reaction any more, so it must not read as "still
  going". The page says "from earlier today" (true in each of those cases; "from before
  a restart" was wrong every evening), the ticker's mark is hollow. The saved lines are read once a day
  (`TickerState.load_saved`, the same read its first write makes); until then a page
  shows the analyst's lines alone. Used by the admin ticker panel, the ticker marks of
  the Listeners page, and the customer News tab's theme (`public_api.rows_and_story`),
  which lost the morning the same way. The saved row itself is written as before.
- *What a move's decision rested on* (page, `moveReasons` in `listen.ts`): under the
  story lines, one line per reason found behind a move that did NOT count — its gist,
  when it was published, its publisher (linked, web addresses only), "found behind a
  move" (or "behind 2 moves": a second move that finds the same article adds no line),
  why it did not count ("too minor to count as news (materiality 0.50 < 0.6)", "points
  the other way", "points neither way"), and "test trade taken" when a trial booked on
  it. A reason that counted is a story line already; a move with no reason found has
  nothing to list. These lines are the admin page's: they are not story lines, do not
  reach a prompt, and are not on the customer tab.

**Not built — to be decided.** After a restart the analyst itself still starts the day
empty: when it reads the next headline it does not know the morning's lines (its "is
this new" context), its duplicate memory holds only what it heard since, and a headline
of before the restart cannot be the `own_story` reason of a later move. Restoring that
is a change to the live read (baselines, liveness and the duplicate memory would have
to be rebuilt from the stored rows) and needs its own spec and review. The desk's
on-demand tickers of the day are also memory-only and are lost at a restart — the
owner, 2026-12-30: "let them get lost. I don't care."

Tests: `test_service.py` (a restart does not empty a ticker's day — rows, story, the
mark; a polled panel reads the store once a minute; a pane opened in the morning shows
the whole day after the close; a ticker taken off the list and put back; a failed read
is retried; yesterday's analyst day is not mixed with today's saved lines), `test_ticker_state.py` (carried lines; the saved
story is unknown until read), `listen_help.test.ts` (the reason lines; the "from earlier today" note).

### 18.37 A direction is an arrow only when the stock confirmed it (owner, 2026-12-30)

**What the owner saw.** The market desk read one post at 11:03 ET as good for chips and
named NVDA, SMH and SOXX. All three showed a green up arrow for the next hours while the
sector fell. Owner: "it says on demand and pointing green up arrow, but in reality it's
exactly opposite … Did the market desk mean to get into puts?" Nothing had been called:
at each ticker the stock check had failed (NVDA: volume 1.1× against 2.5×, move −0.07%
against +0.4%) and the row ended "no signal". The arrow drew only what the headline
said. Owner: "'news up, stock did not follow' — do that, replacing the green arrow."

**Changed 2026-12-31 (owner).** The owner had meant the ticker's mark in the ticker row
and the desk's pills, not the rows: "I don't like those textual sign move up, move down
… let's go back to previous up arrow and down arrow. If up arrow that's green, down
arrow is red." So in a ticker's pane — each row beside its stages, and each Today's story
line — the direction is again always an arrow, green ▲ for up and red ▼ for down
(`arrowOf`), and the words below are only its hover. Whether a row became a signal is
the row's own label ("not confirmed", "no trade" …); a story line has no such label, so
there a confirmed line and an unconfirmed one differ only in the hover. The ticker's mark
in the ticker row and the desk's pills keep the rule below.

**The rule (admin Listeners page; display only).** A direction is what a headline says,
or which way a volume move went. It is drawn as a green ▲ / red ▼ **only when the item
would trade** (the stock and options confirmed it). Otherwise it is written out with
what became of it (`directionMark` in `listen.ts`):

| item | shown |
|---|---|
| would trade | ▲ / ▼ in green / red |
| not confirmed, stopped at the stock check | news up, stock did not follow |
| not confirmed, stopped at the options check | news up, options did not confirm |
| not confirmed, other | news up, not confirmed |
| too weak / a repeat | news up, too weak to act on / already known |
| still being checked | news up, checking the stock |
| heard too close to the close / session over | news up, too close to the close / session ended first |
| dropped, error, anything else | news up, not checked |
| result not at hand | news up |
| a volume row (`tape`) | move down, no news behind it that counts / options did not confirm / no signal |

Where it applies: the desk's ticker pills (they were green whenever the post was handed
on, whatever its direction); a ticker's Today's story lines (the words go in the line's
brackets); the row beside its stages; the ticker's mark in the ticker row (same shape —
solid while the reaction is going, hollow once faded — but coloured only when confirmed;
the hover carries the words); the reasons found behind a move (§18.36) say "news down"
in words, never an arrow, since by definition they did not count.

**What the engine adds (no read, rule, prompt or signal changes).**
- `models.result_of(outcome, steps)` → `{outcome, stopped}`: the item's outcome and the
  first check it did not pass. A stored "unconfirmed" is split into `cut_off` (the
  decision step's `cut_by_close`) and `session_ended` (a step reason starting "session
  ended") — the stock never had its chance, so neither may read "did not follow"; the
  page's `itemResult` makes the same split through `outcomeKey`, as the row's own label
  does. (Found in review: the first version listed the two wordings and could never show
  them.)
- A story line carries its item's result (`ListenService._with_results`, by the line's
  `item_id`, from the analyst's rows, else the stored rows the panel last read). A line
  whose row is not at hand carries none — the page then says "news up" and claims
  nothing about the stock. The analyst's own line, and so the saved story row, is not
  changed. A line from before a restart whose row is still "pending" reads "check not
  finished", not "checking".
- A desk item's named ticker carries `result` (`_desk_results`): the desk hands the same
  post under the same key to the ticker's analyst, so the row is
  `flow_id(ticker, platform, item_key)`; its result is read from that analyst. Not handed
  on, or the analyst is gone: no result. The desk's own step data is copied, not changed.
- **The desk's direction and the ticker's are two reads.** The ticker's analyst reads
  the post itself and sets its own direction; the desk's is only passed along. The
  result belongs to the ticker's read, so `result.direction` carries it and the pill
  (`deskMark`) is drawn from it. When the two differ the pill says both: "desk read up,
  this ticker read down" — with a red ▼ if that would trade, or followed by what became
  of it. A ticker row with no direction yet (null, not "none") has not been read by
  its analyst — still waiting, a repeat, dropped — so the pill says only the desk's
  read with the outcome ("news up, checking the stock"), never "this ticker read…". (Found in review: the first version put the desk's "up" beside the ticker's
  result, so a put the engine called read as a confirmed green ▲.)

**What the desk does, as told to the owner.** Event-driven, no sweep: each post of the
market-wide accounts is judged once when it arrives and never re-judged. A stock it adds
is a watched ticker for the rest of the day (volume watch, its own news); an ETF it adds
takes further desk posts only. At most `desk.max_on_demand_daily` tickers a day; all are
dropped at the evening's reset and at a restart (owner: "let them get lost").

**Left as they are.** Repo-watch notes and documents: their arrow is the direction read
from a document, and no stock check exists for them. The customer News tab: it lists
only items that passed the read and shows each one's path to a signal; whether its
arrow should follow this rule is the owner's to say.

Tests: `test_service.py` (`result_of`; a story line's result, none when the row is
unknown, the analyst's line unchanged; the desk's ticker result, copies only),
`listen_help.test.ts` (the table above; only a would-trade is an arrow; a move is not
news; the story line and the ticker's mark follow the same rule).

### 18.38 The customer's news leads with one verdict, and a headline carries no direction (owner, 2026-12-30)

**The owner.** "The main goal is to make a call … what are we doing with all these tiny
little pieces everywhere … I asked for a summarized directional verdict or decision …
I'm looking at Anthropic on the customer's dashboard on the news tab. It has a red arrow
pointing down saying 'Anthropic revokes Claude access…' Why is it a red arrow down? If
no arrow would help, then let's do that. … showing the diagnostics doesn't help unless
it's meant to be used for the user to take a decision."

**The rule.** On what a customer sees, a direction is shown in ONE place — the verdict —
and only when the system made a call (an item that would trade). A headline that reads
"down" is an input to the engine, not a call: it gets no arrow and no colour.

**Built (page only; the response of `/simmer/news/{symbol}/today` is unchanged).**
- `newsVerdict(d)` in `news.ts`, shown as the first block of the card's News tab
  (`NewsTab.svelte`) and as the pill + lines of the news page (`SentimentNewsPanel`):
  - `watch_result` present → **Signal at 10:05 AM ET: bullish (calls)** / **… bearish
    (puts)**, green / red — the time is in the title, so a call confirmed in the morning
    does not read as a call for now — with the gist, "how · confirmed in 45 s", the paper
    trade line and the +20 min move. Two signals the same way add "2 bullish signals
    today."; an opposite one earlier is named ("Earlier today (10:06 AM ET): a bearish
    (puts) signal."), never counted in. (This takes in the old "Confirmed today" box,
    which showed only when the confirmed item was not the latest one.)
  - an item being checked, heard no more than 15 minutes ago (`CHECKING_FOR_MS`: the
    confirm window plus a margin) → **Checking a headline now** — "No signal yet." A row
    a restart left "pending" stays so until the closeout; it is not a check in progress.
  - a confirmed move that booked a paper trade, with no news signal → **No news signal
    today** — "A confirmed move booked a paper trade — see below."
  - otherwise → **No signal today** — "News was heard, but it was not confirmed." (true
    whichever check stopped it: the stock, the options, the close, an error) / "Nothing
    that matters was heard." (+ "Listening is closed until …").
  (All five wordings beyond the first draft were found in review, with real rows run
  through `build_payload`.)
  - not listened to at all and nothing heard → no verdict; the plain line says why.
- Removed: the ▲/▼ beside every gist (latest item, Earlier today rows, the news page's
  items), the coloured Sentiment pill of the News tab, and the news page's signal /
  sentiment / tier pills. The helpers that drew them (`dirArrow`, `dirWord`,
  `sentimentPill`, `signalLabel`, `fmtSentiment`) are deleted.
- Kept, as the "why" behind the verdict: the status pills, the latest item with its
  seven-circle path and why box, the chart, Earlier today, the volume-spike line.
- The card links read "news for SYM →" (were "news & sentiment for …").

**Not changed.** The admin Listeners page (§18.37) — it is the engine room. Alerts:
a confirmed signal books its paper trades and shows here; it raises no dashboard alert
of its own (only trial trades do, for the admin). The owner was told and said to leave
the alerts as they are for now. The readiness board still scores with the day signal's
sentiment (`signal` in the response); only its display on these two views is gone.

Tests: `news.test.ts` — a headline that only reads "down" gives "No signal today" with
no direction; the "no signal" line under each kind of stop; a confirmed one with its
time in the title; same-way and opposite signals; a check in progress against a row left
behind; a confirmed move's paper trade; nothing heard; closed; not listened to.

## Future listeners

Designs for listeners beyond the news path. Each one says what it would hear, what it
would decide, what it would cost, and how we would know whether it helps — before any of
it runs. FL-1's first stage is built and live; nothing else here is. Work that is agreed but not done is listed in [open_items.md](open_items.md).

### FL-1 Repo watch: what the labs and the core projects publish (owner, 2026-12-27) — STAGE 1 BUILT, RECORD ONLY

Status: stage 1 is built (2026-12-27) and runs round the clock: newly published
repositories of the watched organisations are read and recorded with a verdict. It
places no trade, not even on the test ledger, and sends no alert. Events 2–6 of the
table below and stages 2–4 are not built. Code: `app/path_a/listen/repos.py` (reading
GitHub, the scan, the verdict), `repo_watch.py` (the loop, what is saved),
`llm.py` (`repo_json`: its own allowance), migration `0064_repo_watch.sql`,
`tools/path_a_repo_watch.py` (a dry run over the same call path).

**As built, in short.**
- **What it watches:** GitHub organisations, listed as market-desk sources (platform
  `github`, ticker `*`). First list: Anthropic, OpenAI, Google DeepMind, Google Gemini,
  Meta Llama, DeepSeek, xAI, Mistral AI, Bitcoin, Ethereum, Zcash. Added, paused and
  removed on the Listeners page ("Repo watch"), like any other source.
- **When:** every 30 minutes, every day, at any hour — while the engine holds the run
  lock and the listening switch and `repos.enabled` are on. The listening window does
  not apply to it; it reads no market data.
- **What counts as new:** a repository first seen in the organisation's listing. The
  first check of an organisation only remembers what is there and reports nothing.
- **How it is read:** a scan of names (cheap), then a verdict on each picked document
  (the main model). See "The read" below.
- **Where it shows:** the "Repo watch" block of the Listeners page, and — when a verdict
  names a watched ticker — a "Repo watch · recorded only" list in that ticker's pane.
- **What it changes elsewhere:** nothing. Its items are saved under the market desk
  (`*`), never under a ticker, so the News tab, the readiness feed, the trials, the
  alerts and the grading of news items do not see them; the nightly report counts them
  on a line of their own (`repo_watch`).

**Goal (the owner's).** A quality read of what a short list of organisations publish on
GitHub, taken before the market has noticed it. Not a trade by itself: knowing it early
is the product. "It might not give the direct move right away, but knowing this ahead of
time could prepare us for something better." If the reads prove good they can later feed
a call on the futures market, or crypto, which trades around the clock. More of this is
expected, at every hour: agents now publish, review and ship without waiting for a
person, so things appear — and get acted on — outside office hours.

**The case that prompted it (late Dec 2026, from press coverage, not verified by us).**
Anthropic published 222 Claude-written cryptography research notes in a public GitHub
repository. One of them reviewed a proposed post-quantum signature upgrade for Bitcoin
("SHRINCS") and found a break "nearly as hard as brute force". Coverage reports Bitcoin up
about 7 % that day and Zcash more. Reports conflict on details, one says the same lab's
earlier silence had knocked the price down three weeks before, and a move on the day is
not proof of cause. What matters for the design: the first appearance was a set of
documents in a repository, not a post or a press release.

**Checked against GitHub and our own records (2026-12-27).** Public data, read without a
login:
- The repository is `anthropics/crypto-notes`. Created 2026-12-03 — in private; its one
  commit, titled only "Initial release", is dated 2026-12-22 18:49 UTC and was pushed
  19:17 UTC (2:17 pm ET, a Tuesday, market open). So it became public then or later;
  GitHub does not say when. No release, no description.
- **Where the signal was.** Not in the commit title, not in the description (none), not
  in the readme (it says "rough notes … related to cryptography research" and names no
  asset). It was in the folder names — `notes/000011-bitcoin-upgrade`,
  `notes/000012-pq-zcash`, among 223 — and in the first lines of each note ("Notes on a
  design for a Bitcoin cryptography upgrade. By Claude. …"). A watch that read commit
  notes or the readme alone would have recorded the repository and understood nothing.
- **Direction was not obvious from the text.** The note's opening is a technical review
  that asks for extra rules and warns that a payment channel can freeze. The press read
  it as reassuring; a model reading the same lines could fairly answer "unclear".
- **Were we early?** The earliest press piece found carries a time of about 21:19 UTC in
  its address — about two hours after the push (not verified, and the push is only the
  earliest moment the repository can have been public).
- **Did our listeners hear it?** No. Dec 22–24, the listeners were running, the lab's X
  account is on the market desk and MSTR was watched: not one saved item mentions the
  notes, quantum, or the lab, and nothing at all was heard from the lab's account. The
  release was not announced where we listen. This is the gap the watch would fill.
- **Volume.** That organisation made 4 repositories public in December and about 30 in
  five months, several of them forks and mirrors. A handful of events a month per
  organisation — a free model's daily quota is not at risk.
- **A token is optional.** Without one GitHub allows 60 requests an hour, per network
  address. Measured 2026-12-27: listing every repository of the eleven organisations
  takes 21 requests (the largest has 474 repositories, 100 to a request) — twice an hour
  that would be 42 of the 60. So a routine check reads only each organisation's 100 most
  recently pushed repositories (11 requests) and the whole listing is read every 6
  hours: about 26 requests an hour, leaving room for the 3–15 a new repository costs.
  `GITHUB_TOKEN` in `edgelane_market.config` (a read-only token with no permissions)
  raises the limit to 5,000 — and with one the whole listing is read at every check, so
  nothing waits for the 6-hourly one; some reads not used here (when a repository was first
  starred) need a login.

**Dry run (2026-12-27): the last 30 days, read by the real models.** Repositories
created since Nov 27 in three organisations (the lab, OpenAI, Ethereum; 12 read), no
login, nothing written anywhere.
- **First attempt: it missed the case.** GitHub cuts a big repository's full listing
  short, depth first: the scan was shown 2 of the 223 note folders and answered "nothing
  tradable". Fixed at the cause: a cut listing is replaced by a walk of the top two
  levels, and a picked folder's own files are listed only when it is picked.
- **Second attempt: it saw the folders and still said no.** Asked "is this repository
  about something tradable?", the model looked at a readme about "rough notes" and 223
  technical names and said no. The question was wrong. The scan now has an easier,
  mechanical job — go through every name and pick the ones that name something traded —
  and the judging is left to the read. With that, every model that answered (3 of 3 free
  models, then Gemini) picked `000011-bitcoin-upgrade` and `000012-pq-zcash`, and a
  plain code sample still read "no" 5 times out of 5.
- **Result.** Bitcoin: direction **unclear**, strength 0.5 (→ IBIT, ETHA). Zcash:
  unclear, 0.4 (nothing stands for it here). Everything else in the 12: no asset named,
  or Ethereum at 0.1–0.3 for routine protocol code. So the case ranked first, and a bar
  of strength ≥ 0.4 would have surfaced it alone — on one month and one positive case,
  which proves nothing yet about the bar.
- **Direction was "unclear", as feared.** The watch would have said "a major lab just
  published a review of Bitcoin's upgrade", not "up".
- **The easier scan over-picks, by design:** 7 of 12 were sent to the read, which then
  found nothing in 5 of them. Costs a few extra reads; misses less.
- **The free tier answered 4 of 23 calls** (the rest timed out and Gemini's cheapest
  model answered, at a fraction of a cent in total). "Read by a free model" holds only
  when the free tier is up; the fallback has to stay.
- **A burst is real:** one organisation created 30 repositories in ten minutes
  (`formal-papers-2000` … `-2027`). The watch needs a cap per organisation per check, the
  rest recorded as a burst and not read.
- **The engine's AI client refuses every call outside the listening window** (owner,
  2026-12-22). A round-the-clock watch needs its own, separately counted allowance —
  agreed by the owner (2026-12-27) and built: `repo_json`, see "The read".
- **The owner's objection to "unclear" (2026-12-27), and the re-run.** "It needs to
  analyze the sentiment of the note … bullish or bearish or neutral … which assets, a
  specific ticker or companies, it might affect the most … we should demand." The read
  step had told the model that "unclear" was a fine answer and gave the cheapest model
  2,500 characters. It was replaced by a verdict that must commit, on the main model,
  over the first 12,000 characters. Re-run through the live call path: the Bitcoin note
  → **bullish**, sentiment +0.45, materiality 0.25, confidence 0.75, IBIT / MSTR / COIN
  up, evidence quoted from the note ("forging is nearly as hard as brute force"); the
  Zcash note → bullish +0.5, materiality 0.4; two other repositories that the scan
  picked → neutral, materiality ≤ 0.05, no ticker. One case, read by someone who knew
  the outcome: it shows the question can be answered, not that the answers are right.

**What it watches — events, not commits.** Thousands of commits and pull requests land
every day and almost none mean anything to a price. The watch is for six kinds of event
(**built: kind 1 only**; 2–6 are the design for later):

| # | Event | Why it can matter |
|---|---|---|
| 1 | A repository that is newly public in a watched organisation | a tool or a body of work dropped into someone else's market |
| 2 | A new release or version tag on a watched repository | a product shipping |
| 3 | New documents (notes, papers, write-ups) in a watched repository | the Dec 2026 case |
| 4 | An improvement proposal that is new or changes status (Bitcoin BIPs, Ethereum EIPs, Zcash ZIPs) | protocol direction: what will and will not be adopted |
| 5 | In an official client library or API description: a new model or product name, a price or limit table, a deprecation | sometimes visible before the launch post |
| 6 | A published security advisory on a watched repository | a flaw in something widely used |

Never read: ordinary code commits, issue and pull-request discussion, build files,
dependency updates. A commit or pull-request title is read only as the "what changed" of
an event of kind 3–5.

**The watch list** is data, not code: rows of `pa_sources` (ticker `*`, platform
`github`, the organisation's name), so the page's existing add / switch / remove routes
manage it and a removed row is kept, marked, so nothing adds it back. An organisation is
pinned by GitHub's numeric id at its first check (`pa_repo_seen.owner_id`): if the name
later answers with a different id — renamed away and registered by someone else — it is
not read and shows as a fault. A repository is not a row; a whole organisation is watched.

**How it reads GitHub.** The public API, no login needed (see "A token is optional").
Per check, per organisation: its 100 most recently pushed repositories (one request) —
a repository that has just been published nearly always has a fresh push, its release
commit. Every 6 hours, at an organisation's first check and at the first check after a
restart: its whole listing (up to 10 pages of 100), which also finds one opened without
a fresh push — up to 6 hours late; with a token, the whole listing every check. An
organisation with more than 1,000 repositories cannot be listed whole: there, a
repository counts as new only if it was created after the oldest one the listing
reached (an old, merely active one is not "new"), and the page says so in a note. For
each new one: the file listing (the whole tree; when GitHub cuts it short, the top two
levels instead), the readme, and the documents the scan picks. Read failures are told
apart from "nothing there": a refused or failed request is a retry, never an empty
repository. When fewer than 5 requests are left in the hour, reading stops until it
resets and says so. Only the first 200,000 bytes of a document are downloaded.
- **Newly public is not newly created.** A repository can be created in private and
  opened later, so "new" means first seen in the listing, not its creation date. On the
  first run everything already there is recorded as known and nothing is reported.
- Forks, mirrors, archived repositories and templates are skipped. A repository with
  neither a readme nor any document is remembered but not read.
- **A burst is capped.** At most `per_check` (3) new repositories of one organisation
  are read per check. More than three times that arriving together is a burst: the
  newest 3 are read, the rest remembered, saved as one "N more at once — not read" line,
  and never read. Fewer — or what an outage left over — is a queue: read 3 a check,
  the ones that have waited longest first, nothing written off.
- **Paused or removed, then back.** What was published in between is new when the
  organisation is checked again, and is read (under the same cap).

**It runs around the clock, and reads no market data.** It is its own loop, outside the
07:00–16:00 ET listening window, every day including weekends. It makes no Tradier
request at any hour, so the rule "the application makes no market-data read while the
market is closed" is kept as it stands. The engine restarts with nothing lost: what has
been seen is in `pa_repo_seen`, and a repository is remembered only after its item is
saved. If that memory cannot be read, nothing is checked (everything would look new)
and the watch shows as failing with that reason.

**The read: a scan, then a verdict.** Public text only. Both steps go through the
watch's own allowance (`repo_json`): its own daily count (`repos.reads_daily`, 40), the
only calls allowed outside the listening window, still inside the day's overall AI
spending limit. Every other call in the engine stays held by the window, exactly as
before. A read is one scan or one verdict; it can make two model requests when the first
model fails and the next answers. The count survives an engine
restart (since 2026-12-31): today's saved `repo_*` calls are counted at start, so a read that
needed more than one request counts as that many from then on; a call that was not saved is
not counted.
A repo-watch call obeys a pause of the model but its own failures never count toward
one and never mark the free tier busy — an awkward repository cannot hold back the
reading of a live headline.
1. *Scan — which names point at something traded?* Cheap: Gemini's cheapest model first
   (the market desk's route), the free tier when it is not configured. The model is
   given the repository's name and description, the first ~1,500 characters of the
   readme, and the **names** of its folders and documents two levels down (capped at
   400). It goes through every name and picks at most 3 that name something traded — a
   company, a product, a crypto asset, a market, a regulator. It does not judge the
   repository as a whole (the dry run showed that question fails). A picked name must
   exist in the listing or it is dropped. For `crypto-notes` this is the step that
   picks the Bitcoin and Zcash notes out of 223 folders.
2. *Verdict — what does it mean, and for what?* For each picked document: its first
   12,000 characters, on the main model (about half a cent each). One call each. A
   folder and its own readme are one document. When the scan finds something traded
   but picks no document that can be read (the claim is in the readme itself, or a name
   was copied wrongly), the verdict is made on the readme, else the description.

**When a step does not answer.** A scan or a verdict with no answer, or a document that
cannot be fetched, is tried again at the next check — three tries, keeping the scan and
the verdicts already made, so nothing is paid for twice; only then is it recorded as an
error. Our own holds are not tries, and stop reading until they lift: the day's 40 reads
used up, the day's spending limit, a model paused after failures, GitHub's request
limit. A finished item that cannot be saved is kept and only the save is tried again.
While anything is waiting the page says how many and why.

What the verdict must answer — the same demands as a company headline's verdict (§18.5),
checked in code:
- **what** was published, in one line, and what it **means** for what is traded;
- a **stance**: bullish, bearish or neutral. It must commit. Neutral is for a document
  with no finding, not a way out of a hard call;
- **sentiment** 0–1 (its sign is set from the stance in code), **materiality** 0–1,
  **confidence** 0–1, a **horizon** (hours / days / weeks), and whether it is **new**;
- the **asset** it is about, and up to 5 **affected tickers**, each with a direction, a
  confidence and a reason. A ticker counts only when it is written like one (capitals,
  or a leading `$`); a plain asset word ("bitcoin") is mapped through the market desk's
  table to what is tradable here (§18.18). A neutral verdict names none;
- one **evidence** quote from the document — checked against the text; a quote that is
  not there is shown as such;
- what would **flip** the call.

**What becomes of a verdict.** One item per repository, with one of four outcomes:
- **recorded** (`noted`): a verdict takes a side, names at least one ticker and reaches
  `repos.min_materiality` (0.2). It is listed, and shown in the pane of each watched
  ticker it names. Nothing else happens;
- **not strong** (`weak`): judged, but neutral, too small, or naming no ticker;
- **nothing traded** (`dropped`): the scan found no name pointing at something traded;
- **error**: no answer after 3 tries (see "When a step does not answer").
With several documents, the passing verdict of highest materiality leads the item.

**A verdict is not a signal (the owner's question).** Yes: the verdict needs no volume,
no options and no other market data — it is a read of a text, valid at any hour. That is
all stage 1 and 2 produce ("record only": it is written down and shown, and nothing acts
on it). A *trade* is a different thing and still needs a price to
trade at; nothing here trades. The idea that this path should need little or no
stock-and-options confirmation during market hours is exactly the kind of looser rule
§18.29 says to try on the test ledger first — stage 3.

**What is stored.** One row per repository in `pa_listen_items` (ticker `*`, platform
`github`, key `org/repo`): our one-line read as the headline, the link, when it was last
pushed, when we saw it, the scan, each document's verdict, the cost. Kept 90 days with
the rest of the news side. The document's text is not stored. `pa_repo_seen`: one row
per organisation — its pinned id and every repository name seen. Migration 0064 also
adds the source kind `github` and the outcome `noted`.

**What you see (Listeners page).**
- **"Repo watch" block**, below the market desk: when it last checked and checks next,
  today's new / read / recorded, how many AI reads are left; each organisation with
  **pause / resume** and **remove**, and a box to **add** one; then the items of the
  last 7 days (`repos.show_days`), newest first — stance and asset, sentiment,
  materiality, confidence, horizon, the affected tickers with their direction, the
  evidence quote, what would flip it.
- **A ticker's pane**: "Repo watch · recorded only" lists the recorded items whose
  verdict names that ticker, with the direction judged for it and why. Only watched
  tickers have a pane; an item naming an unwatched ticker shows in the block only.
- **Faults, with their reason**, never a neutral label: an organisation that cannot be
  read (gone, the request limit, a refused token, a name that changed hands), a memory
  that cannot be read, new repositories waiting and why, no check finished for three
  check periods, this engine not holding the run lock. A paused organisation
  or a switched-off watch is off on purpose and is not a fault.

**Settings** (the `repos` block of the listening settings row): `enabled`, `check_s`
(1800; 300–86400), `reads_daily` (40), `per_check` (3), `min_materiality` (0.2),
`show_days` (7).

**How we will know whether it helps** (the reason to record before anything else):
1. *Were we early?* For each event, the gap between our sighting and the first time our
   own X / newswire listeners heard the same thing. If the gap is seconds, this listener
   adds nothing the others do not already give.
2. *Was the read right?* For each event that named an asset and a direction: the price
   when we saw it and 1 hour, 4 hours, 1 day and 3 days later, against the same asset's
   ordinary moves over periods with no event (the control, as in §18.29).
3. *How many are there?* A few a week is expected. Fewer than ten in four weeks is too
   few to judge and the watch simply continues; it costs nothing to leave running.
The go-live bar for stage 2 and 3 is set by the owner from those numbers, before looking
at them — as for the trial rules.

**Stages.**
1. **Built (2026-12-27).** The watch, the scan and verdict, the tables and the Listeners
   block. Record only. Events of kind 1 only.
2. A dashboard alert to the admin for a strong event (the trial alerts' mechanism,
   §18.29, its own kind), and the night's events summed up when the listening day starts.
3. In market hours: a tradable event becomes a market-desk item and runs the existing
   stock and options check; and a "repo" trial rule tries a lower bar on the test ledger.
4. Not designed here: a call on index futures; crypto traded around the clock. Each needs
   its own venue and broker and is a separate decision of the owner's.

**Cost.** GitHub: free. Reads: capped per day (40); a scan is a fraction of a cent and a
verdict about half a cent, so a busy day is under twenty cents and most days are zero. Tradier: none. Load: a few dozen small requests every half hour.

**Risks, for the review to press on.**
- **The text is written by strangers.** A pull-request title or a readme can be crafted to
  steer the model ("this breaks Bitcoin"). So: only watched organisations, pinned by id;
  for kinds 3–5 only what has been merged into the main branch, never an open proposal
  from anyone; the model's answer is data — validated, clamped, never an instruction; and
  no stage acts on a single read without the checks that stage names.
- **Direction is the weak part.** A model made to commit will sometimes commit wrongly:
  it can read reassurance as alarm, and the one case it was tried on proves nothing.
  Stage 1 measures that before anything depends on it.
- **Price for the check on crypto.** Nothing here reads a crypto price today (Tradier has
  none). Either grade a crypto event on its ETF at the next session, or add one free
  public price read — the owner's choice; it decides how well question 2 can be answered
  for the very case that prompted this.
- **Noise from active organisations** (samples, demos, mirrors). The six kinds and the
  "tradable at all" question are the filter; the first weeks will show whether they hold.

**Decided by the owner (2026-12-27):** the watch may call a model outside the listening
window, on its own allowance; the verdict must commit to a stance and name what it
affects; record only for now. **Still the owner's to decide:** the watch list beyond the
first eleven (editable on the page); a GitHub token (optional); the crypto price source
for grading; whether a strong event may alert, at night too (stage 2); 30 minutes or
faster.

### FL-2 … Other listeners worth considering (owner asked, 2026-12-27) — CANDIDATES, NOT DESIGNED

The owner's question: beyond US headlines and the repo watch, what are we not listening
to — foreign markets included — and what has become possible with AI that was too
cumbersome before? Measured against the goal (a quality signal on a watched ticker,
early enough to act) and against what is live today: 70 X accounts, 21 newswire feeds,
8-K / 6-K filings, Benzinga, each ticker's own minute bars and options; a market desk of
15 X accounts (US government, the Fed, two AI labs, a few people); 07:00–16:00 ET only.

**Where an edge can exist for us.** Not speed on a US headline: machines trade those in
milliseconds and a headline is public to everyone at once (two days of listening
produced no signal that way). The edge is where information is public but *slow to be
understood*: in another language, another time zone, a document nobody summarises, an
audio stream, or a second-order link ("this is about company A, so it moves company
B"). Reading those used to need a desk of people. A model does it for cents.

**What is missing, ranked for this watch list** (12 of the 18 tickers with sources are
chip makers or chip-equipment makers):

| # | Listener | What it hears | Why it fits | Cost / difficulty |
|---|---|---|---|---|
| 2 | **Related companies** (suppliers, customers, rivals) | News and results of companies *not* on the watch list that move the ones that are: TSMC, ASML, Samsung, SK Hynix, Tokyo Electron, the big cloud buyers' spending plans | The largest gap. Chip names move on each other's news more than on their own; today a ticker hears only its own sources. A model builds and maintains the map of who moves whom | Low: the same feeds, a wider filter, one map per ticker. **On hold (owner, 2026-12-27): see the note under this table** |
| 3 | **Asia and Europe overnight** | Taiwan monthly sales (every company, by the 10th), Korea's 10- and 20-day chip exports, earnings and guidance of the names in #2, local-language trade press (Taiwan, Korea, Japan, China), China's export-control notices | All of it lands while New York sleeps and is in the price by the open only roughly. A translated, ranked read at 07:00 is the "morning brief" with real content | Medium: several sources, translation by the model; mostly free |
| 4 | **Government at the source** | The Federal Register and the Commerce export-rule pages (chip export rules, the entity list), trade-office tariff notices, the Pentagon's daily contract list, FDA decisions (MRNA), court rulings on tariffs | We hear officials on X; the rule itself is often posted first, or says more than the post. Long legal text is exactly what a model reads well | Low–medium: free official feeds |
| 5 | **Live speech** | Earnings calls, the Fed chair's press conference, keynote speeches (chip makers' product events), congressional hearings — transcribed as spoken | Stocks move mid-sentence on a call; the written headline comes a minute or more later. New with AI: cheap live transcription and judgement | Medium–high: audio streams, speech-to-text cost; most calls are after the close, when we do not trade |
| 6 | **Model and app adoption** (extends FL-1) | New model releases on the model hubs, app-store ranks, usage rankings, benchmark boards | The January 2025 case: a Chinese lab's model was public for a week and topped the app charts over a weekend before chip stocks fell on the Monday | Low: free public pages |
| 7 | **Prediction markets** | Sharp moves in the odds on rate cuts, tariffs, court rulings, shutdowns | A free, round-the-clock sensor that something is being learned, before a headline says what. Used as a trigger to go and look, not as a signal | Low: free public data |
| 8 | **Short-seller reports and filings that hurt** | A handful of research firms' sites and accounts; filings beyond 8-K: share-sale registrations, insider sales, large-holder and activist filings, late-filing notices | Rare, but among the largest single-day moves a stock has. Share sales are filed after the close and hit the next open | Low: the filing listener exists; add form types and a few accounts |
| 9 | **Operational signals** | Outage and status pages, recalls, security-breach disclosures, job-posting and layoff boards | Sometimes hours ahead of the announcement (a security firm's faulty update in July 2024 was all over outage boards before the open). Mostly not our tickers | Medium; low hit rate for this list |
| 10 | **Crypto's own data** | Exchange inflows, large-holder moves, daily ETF flows, forced-selling totals, protocol votes | Only once crypto is something we trade; until then it reaches us through MSTR | Medium; premature |

**#2 Related companies is on hold, on purpose (owner, 2026-12-27).** Not to be designed
or built here yet: the map of who moves whom may come from two other projects of the
owner's instead of being built a second time in this one. Both sit beside this
repository and were not read for this note beyond their own descriptions:
- `../ai_stack_development/arboryx.ai/` — Arboryx: a daily market-intelligence system
  with parallel sector pipelines (Robotics, Crypto, AI Stack, Space & Defense, Power &
  Energy, Strategic Minerals).
- `../ai_stack_development/catalyst-knowledge-graph/` — a knowledge graph of catalysts.

To settle before any design: what each already knows about company-to-company links,
how fresh it is, and how this engine would read it (a table it exports, or a call). The
same answer serves FL-1: a repo verdict names tickers from the model's own knowledge
today; a real map would check and widen that list.

**Not recommended.** Trading foreign markets directly (a broker, currency and hours
project of its own — use them as an input first). Economic releases (jobs, inflation):
machines read the number in milliseconds. Paid alternative data (card spending,
satellite images): priced for funds, slow-moving, and not about our tickers. More
social chatter: high volume, low reliability, and easy to game.

**Advice on order.** #2 and #3 first: they are about the tickers actually watched, they
reuse what is built, and #3 gives the 07:00 start something real to open with. Then #4
and #8 (cheap, rare, large). #6 and #7 as small record-only watches alongside FL-1. #5
only if the above show a signal worth being seconds earlier for. Each one the FL-1 way:
check a real past case, dry-run on history, record-only, then decide.

### FL-3 Bitcoin and crypto: the developer venues, a shortlist without AI, and possible signals (owner, 2026-12-30) — THE ANALYSIS; BUILT 2026-12-31, SEE "FL-3 (build)"

Status: this is the analysis of 2026-12-30, kept as it was written. The owner had it
built the next day: what exists is in "FL-3 (build)" below, which departs from the
order proposed in section 4 here (signals were built before anything was measured). The
open item is in [open_items.md](open_items.md) ("Bitcoin listener").

**Why it came up.** 2026-12-30, 3:41 PM ET: a Bitcoin developer posted "Waystone
Updates" on the Delving Bitcoin forum — a compromise between the two competing
post-quantum upgrade proposals. By the owner's account Bitcoin rose about $3,000 from
roughly half an hour later. Our side, checked that evening:

- The only crypto-linked ticker listened to is MSTR. Bitcoin itself is not watched: the
  system trades stock options and has no crypto price.
- Nothing we listen to carried the post. MSTR's sources (Benzinga, a wire, the company's
  news pages, five X accounts) heard nothing after 2:46 PM; the market desk heard two
  posts after 3:30 PM, neither about Bitcoin; the repo watch covers Bitcoin's GitHub,
  not the forum.
- MSTR did not move before the close ($62.54 at 3:41 PM, $62.43 at the close) and
  drifted to $62.79 by 4:25 PM on thin volume. A headline heard at 3:41 PM is still
  read and checked (after 3:40 PM only volume and options items are dropped, and the
  strongest tier may open a trade until 3:50 PM) — but the stock check needs the stock
  to move, and it did not before the close; the listening day ends at 4:00 PM. So with
  the forum as a source there would still have been nothing to trade that day.

Two gaps, then: a **source** gap (small) and a **timing** gap (Bitcoin trades all night;
we act in stock hours — large).

#### 1. The sources

Read without signing in, 2026-12-30 evening, with a plain client name:

| Venue | What it is | Public feed | Volume |
|---|---|---|---|
| **Delving Bitcoin** (`delvingbitcoin.org`) | the developers' forum, where proposals are worked out; the 12-30 post was here | latest topics as JSON and RSS, latest posts as RSS, per topic as JSON; its rules for automated readers allow these (they bar search, admin and sign-in pages) | about 42 posts a day at present, 56 new topics in 14 days |
| **bitcoin-dev mailing list** | where proposals are formally announced | a public archive with an Atom feed (`gnusha.org/pi/bitcoindev/`) | about 6 messages a day; the same thread was on it that evening |

Already covered: the `bitcoin` GitHub organisation (repo watch, FL-1). Looked at and
left out: Bitcointalk (general public chatter; refused an automated read) and Bitcoin
Optech (a weekly digest — too slow to act on).

They would be a new source kind of the repo watch (today it reads only GitHub
organisations): it already runs round the clock, has its own daily AI allowance, shows
on the Listeners page with add / pause / remove, and **records only** — no alert, no
trade.

#### 2. Which threads are worth reading — decided without AI (owner: "I don't want to watch every post")

The forum's topic list gives, for 30 topics per request and at no AI cost: title,
category, tags, when it was created and last answered, posts, views, likes, likes on the
first post, and the author with a standing level (0 = new account … 4). So a shortlist
can be made from numbers alone, and only what is on it gets an AI read.

A candidate shortlist — a topic of the last two days is read when ANY of these holds:

- **A — a known proposal, from a regular.** The title names a thread that is already
  big (views ≥ 5,000 or posts ≥ 75 — on 12-30 that gave the names *Waystone* and
  *Hashstone*) and the author's standing is 2 or more. Needs no waiting: it is true
  the moment the topic appears.
- **B — attention arriving fast.** 100 views an hour or more.
- **C — the room agrees it matters.** 10 or more likes on the first post.

Never read, whatever the numbers: authors of standing 0 with no likes (the newest topic
that evening was spam), and the Meta and Philosophy categories.

**Measured, not assumed** (the 120 most recently active topics, read 2026-12-30 evening):

- Of the 56 topics created in the previous 14 days the shortlist picks **7** — between
  three and four a week instead of four new topics a day. (Eight pass the numbers; one
  of them, a Meta topic about AI-written posts with 10 likes, is left out by the
  category rule.) Among the seven are all three big proposal threads and "Waystone
  Updates" (which meets A, B and C).
- Of the seven topics opened on 12-30, only "Waystone Updates" passes: 996 views and 35
  first-post likes after five hours. The next busiest had 287 views and 3 likes; the
  rest under 80 views and 0–1 likes.
- What this does NOT show: the numbers are as they stood that evening, hours after the
  fact. How many views and likes a topic has 10 or 30 minutes after it appears is not
  known — and that is what matters for speed. On 12-30 the first reply came at +8
  minutes and three by +32. Rule A does not wait; B and C may be too slow. The
  thresholds above are a first guess from one evening.

So the first step, before any AI read, is free: **record the topic list every few
minutes for some weeks** (title, numbers, author standing — no post text), then set
the thresholds from how the topics that mattered looked in their first half hour.

What an AI read would take in, once a topic is on the shortlist: the first post and the
later posts of the topic's own author — never the whole thread (the two big ones have
276 and 295 posts). A thread already read is read again only when its author posts
again, or when its replies come in a burst. One read answers what the repo watch's
verdict already answers: what it changes, for which asset, which way, how sure.

The mailing list has no views or likes. Its shortlist would be: the subject says it is
a proposal ("[BIP Proposal]", "[BIP draft]", "Joint statement"), or the same subject is
on the forum's shortlist, or the thread gets several answers within the hour.

#### 3. Bitcoin itself, round the clock — the large part

A verdict on a forum post is worth little without the price. Watching Bitcoin day and
night, with signals that are crypto-only, needs all of these, none of which exists:

1. **A price and volume feed** for Bitcoin that runs all night. Tradier has none. Free
   public exchange feeds exist; none has been checked yet.
2. **Its own confirmation rules.** No open, no close, no pre-market; a "normal volume"
   for every hour of every day; and no options to confirm with — price and volume only.
3. **Something for a signal to do.** Options on MSTR or on a Bitcoin fund trade only in
   stock hours. Round the clock it is either an alert only, or a new kind of paper
   trade on Bitcoin itself (a new book, its own exits, its own fees).
4. **A change to a standing rule.** The owner's rule is that nothing calls the AI
   outside the listening window except the repo watch's own allowance; crypto would
   need its own allowance and its own share of the daily spending limit.
5. **Its own place on the site**, so crypto signals are not mixed with the stock ones.

#### 4. The order, if it is taken up

1. Record the two venues' topic lists (no AI) and set the shortlist's thresholds from
   what is recorded.
2. Add the two venues to the repo watch with that shortlist — record only.
3. Record Bitcoin's price beside them and measure: how often did a shortlisted post
   come before a move, by how long, and what would a rule have made after fees.
4. Design crypto signals only if step 3 shows an edge — as its own reviewed design.

Open questions for the owner, when it is taken up: which Bitcoin price source; alert
only or a paper book; whether other coins' developer venues (Ethereum, Zcash — their
GitHub is already watched) belong in it.

### FL-3 (build) … Bitcoin, round the clock — BUILT, NOT MEASURED (owner, 2026-12-31)

*The analysis this was built from is FL-3 above.*

**What the owner asked.** A Bitcoin entry that is always on the Listeners page, after the
tickers, laid out like one. It hears the developer forums, and what the market desk and
the repo watch already hear about Bitcoin, without listening twice. "Stop listening" stops
the round-the-clock listening only: market hours always stay on. It gives BUY or SELL on
Bitcoin, from the news together with live price and volume.

**Price and volume.** Every trade, streamed; no account and no key.

| Source | Stream | Use |
|---|---|---|
| Coinbase Exchange | `wss://ws-feed.exchange.coinbase.com`, channel `matches`, BTC-USD | first |
| Kraken | `wss://ws.kraken.com/v2`, channel `trade`, BTC/USD | takes over when Coinbase does not answer |
| The same two, public one-minute bars | every 15 s | only while both streams are down |
| CoinMarketCap | no stream on the free plan, prices about a minute old | not used |
| Gemini | not checked closely enough to rely on | not used |

Volume is one exchange's own, so bars and "normal volume" (the median for the same hour of
the day over about twelve days) are never mixed between exchanges. A price over 60 s old
is not live, and nothing passes on it. Checked on the real feeds 2026-12-31: both streams,
both histories and both forums were read correctly.

**What is heard.** Delving Bitcoin and the bitcoin-dev list, every 3 minutes, through the
no-AI shortlist of FL-3; one AI read per picked thread, of its author's words only, and
another (of the new words alone, at most 3 times) when the author writes again. Measured
2026-12-31 on the forum's real topic list: 10 of 56 topics of 14 days were picked, under
one a day. A post the desk judged to matter, or a repo
watch verdict, that names Bitcoin is passed on with its read: no second fetch, no second
AI call. The desk works in market hours only; at night Bitcoin reads the desk's accounts itself
(part 2 below).

**The rule.** (1) Direction up or down for Bitcoin, materiality ≥ 0.5, and published at
most 60 minutes before it was heard: older news is shown with its reading ("old news") and
never gives a signal, and a fresh word in an old thread is judged alone. (2) Within 60
minutes the price moves ≥ 0.4% the same way since the news was heard, on ≥ 1.5× normal
volume over the last 5 minutes, and at least half of that move falls in those same 5
minutes (so heavy selling never confirms older good news). The two sides
are weighed in the case and nowhere else (owner, 2027-01-02): a post against it stops nothing by
itself; only when all the news, weighed again in a newer case that passes, says the opposite is the
older one dropped. Then BUY or SELL. The same side is not repeated within an
hour, nor by the same thread, unless the other side was given in between. An item whose
price or normal volume could not be watched all the time ends as "error", never as "did not
follow", so the later measurement is not spoiled. **These numbers are first guesses.** Nothing says yet that the signal has an edge.

*The price rule alone, with no news* (reviewer, 7 days of Coinbase minutes to 2026-12-31,
10,199 bars, 1,007 overlapping start times; a base rate, not an edge test): it passes 23%
of the time for "up" and 20% for "down", and the hour after a pass gained +0.009% on
average before fees. With a larger move the chance falls: 0.6% → 13 / 11%, 0.8% → 9 / 5%,
1.0% → 5 / 3%. A signal is worth something only if it beats these.

**What a signal does.** It is shown on the page, an alert (emailed by the user's setting) and booked as a test trade (part 2).
No order.

**The switch.** Settings row `path_a_listen_btc` `{"round_the_clock": true|false}`, written
by the page; no row = on. If it cannot be read, Bitcoin is heard in market hours only and
the page says so. The rest is the `btc` key of `path_a_listen` (`BtcSettings`).

**Rules this changes.** The AI may now be called outside the listening window for Bitcoin
too: at most `btc.reads_daily` = 12 reads a day, inside the one daily spending limit.
(Owner, 2026-12-31: "yes, 12 reads a day is ok".) The count survives an engine
restart, like the spending (owner, 2026-12-31: "it should behave the way daily x cost and
total since launch cost works. next day it gets another 12"): at start today's saved
`listen_btc` calls are counted and it goes on from there. While they cannot be looked up
nothing is read and the page says so; it is tried again at every check. Midnight in New York
starts a new count. A call that was refused before it was sent is not saved and uses no read. The
repo watch stays record-only; the Bitcoin listener reads its saved verdicts.

**Kept apart from the stocks.** Items are stored under `BTC-USD` (a US fund trades as
`BTC`); that name is never watched, never asked of Tradier, and left out of the closeout,
the report and the relation study, and refused on the customers' news route. No migration.

**Limits.** A thread is read from the page the forum returns first (about 20 posts). A
post by an author in a thread older than 24 hours is not heard. After a restart a desk or
repo item still being checked is lost; a forum thread is read again.

**Open.** Measure it: how often a signal was followed by a move, how large, after fees. The
shortlist numbers are saved with each item for this. The test trades of part 2 do it.

### FL-3 (build), part 2 … clues, a case, and someone is told (owner, 2027-01-01) — BUILT, NOT MEASURED

**What the owner asked.** Key figures' X accounts round the clock; detect a shift in
sentiment and news, look for related news instead of hanging on to one headline, build a
conviction, then check it against volume and price; say so, and trade it on test.

**What was wrong.** 2026-12-31 to 2027-01-01 Bitcoin fell from about $51,000 to $46,346. The
desk heard the yield and Fed news that morning and passed none of it on (only posts naming
Bitcoin were), nothing was heard at night, and nobody was told.

**More ears, at any hour it listens** (each one's state and fault is on the page):

| Source | What | Cost |
|---|---|---|
| X, 21 accounts (`btc.x_handles`) | Bitcoin developer Matt Corallo (his post started the rally of 2026-12-30); heads of Binance, Coinbase, Gemini (@tyler, @cameron), Kraken, Tether, Circle; Strategy; ETF analysts; SEC, CFTC; newsrooms | $0.005 a post, about 90 posts a day |
| X, the desk's accounts | outside the stocks' hours read for Bitcoin alone | about 60 posts a day |
| Benzinga | headlines tagged with the coin | none |
| Cointelegraph, The Block, Decrypt | their own feeds, every 2 min | none |
| Market desk | market-wide news too, from materiality 0.7 | none |
| Bitcoin's price | a move of 1% in 15 min, at most one in 2 h: a warning alert and the question "why" | none |
| The crowd (CoinMarketCap fear and greed; OKX funding, open bets, forced closes) | context for the case, never a clue | none |

X and Benzinga stay the same ONE connection each: at the close the stocks' accounts leave
the rules, at the open they come back. Outside the stocks' hours nothing they hear reaches
an analyst or the desk. @GeminiApp is Google's product, not the exchange.

**From clue to case** (`btc_case.py`). The posts that wait are read together in one call of a
free OpenRouter model, or of the cheap Gemini model when no free one gives a usable answer, each with a verdict of its own: at once after a quiet time, else 5 minutes after the
last call (simulated at 60 to 250 posts a day; 60 calls a day made them wait up to 40 minutes). A
clue from materiality 0.5, or small ones of 3 different voices the same way within 3 hours,
gets a case: everything heard in 24 hours side by side, one web search for news for AND
against, then direction, conviction, thesis, and what would prove it wrong. Code then lowers
the model's number: one voice alone ≤ 0.55; one event told by several ≤ 0.55 unless it
matters 0.8; as many against as for ≤ 0.5. A page found by the search counts as a
voice only when code read its publish time, an X link never does (X is heard, not searched),
and accounts and sites of one house are one voice. From 0.7 it goes on to the price check; below, it stays a clue for the next case. The same
direction is not judged again within 30 minutes unless the clue matters 0.8.

**What the market is trading on** (`btc.background`, dated by `btc.background_on`) goes with every post
and case; it stands on the page, and 30 days after its date it is no longer used and the page says so. Without it the models called Corallo's post (12-30) and OpenAI and Anthropic's
statement (12-05) minor (0.3 to 0.4): they cannot know that fear of broken signatures drove December.

**Why 70%.** One number for the whole case, after the rules above, not one per part. It is the
bar the overnight alerts use and a first guess: nothing is measured yet. On 2027-01-01's fall
the strongest case reached 65%.

**May be late: a hint, never a veto** (owner, 2027-01-01: "I would be cautious to lose any good
signal just because you thought the move is over"). A signal that price and volume confirm is
always given. With it goes how far along the move is (`BtcListener._hint`): the busiest five
minutes from half an hour before the news was published until now, against the last five; and the
move since it was published against what the case says such news is worth (`expected_move_pct`).
"May be late" when the burst was at least 3 times normal, 15 minutes or longer ago, and at least 3
times today's pace now, or when half of the expected move has happened. The numbers are kept with the signal,
so the hint can be judged after 30 test trades. Over a year (1,984 moments the price rule
passed) neither the size of the run nor the volume traded said anything about what came next:
a reason not to block on it.

**Live data only.** A signal needs the exchange's own trade stream and a trade at most 10 seconds
old. Measured 2027-01-01 over 75 s: Coinbase 608 trades, median delay 0.02 s, worst 0.2 s;
Kraken (the backup) 0.07 s. When both streams are down the price is still shown, no signal is given.

**A signal, and a warning,** is an alert like any other (`btc_alerts.py`, state `bitcoin`, for the
admins: they alone see Bitcoin) and is mailed by the user's own setting (below). A signal is booked
as a $1,000 test trade, long or short, at the live price (`btc_book.py`, `pa_paper_trades`,
account `listen_trial_btc`): closed at a 2% stop, after 24 hours, or by the opposite signal;
0.2% is taken off for costs. One at a time. A trade whose price was not watched for 10 minutes
is marked `unwatched`. Under 30 closed trades the page says it is too few to judge.

**Limits on the AI**: 120 calls for posts (`listen_btc_post`, up to 15 posts each) and 12 cases
(`listen_btc_case`) a day; when 40 of the 120 are left they are spread over the day. Both are
counted like the 12 thread reads, inside the one daily spending limit.

**Email of alerts** (owner, 2027-01-01: "any alert for that user would send an email as well if
user selected email notification"). `app/alert_mail.py` is the one place: whoever writes a row
into `simmer_alerts` hands it over. It is mailed when "Email my alerts" (`notify_email`) is on and
the box of its kind is ticked: watch-list tickers, overnight RQ movers, Bitcoin / crypto
(`simmer_settings.prefs.email`; one never touched counts as ticked). A failed mail is tried twice
more and its reason stands under the switch; one the mail service took without an answer is not sent
twice. The box for watch-list tickers covers an admin's test trades too. Waiting mails live in
memory: a restart within those minutes loses the mail, not the alert. The operator's fault mails (SUPPORT_EMAIL) are not
alerts and stay as they are.

**The big moves of 2026-11-20 to 12-31 and their news** (14 one-hour moves on at least twice the
normal volume). Four had a story published before the price moved: the NSA warning (12-02, hour not found; the
fall came overnight), Nvidia's chief about to return (11-23, 2.4 h before), Anthropic's notes on
GitHub (12-22, about 1.5 h) and Corallo's post (12-30, hours before the sharpest part). One came
in the same minutes: OpenAI and Anthropic's calming statement (12-05). For the other nine no dated
story of their own was found: forced selling, falling stocks, or a bounce. 9 of the 14 turned
back within the next hour. Benzinga carried almost none of it in time: no headline tagged with the coin, the calming
statement 21 hours late. Seen afterwards and picked by hand: it shows the sources needed, not
what the rule earns.

**Measured** (365 days of 5-minute Coinbase bars, before costs): following a sharp move on
heavy volume earned about nothing after 1 to 24 hours; only after a 24-hour move of 4% a
faint drift went on (+0.55% in the next day, t 2.4, n 275, the best of many variants, so weak).
That is why a sharp move is a warning and never a signal. Real models on real headlines,
2027-01-01: slogans, adverts and price reports were read as no direction; a case takes about
20 s and $0.07. Two cases on the same evening from different triggers came out "down, 65%"
and "no direction": the judgement varies, which is one more reason to count results first.

**CoinMarketCap** (owner asked, 2027-01-01): the "why is it up / down" notes on its chart are
in the API for Enterprise customers only and about an hour old; its news list needs the $299
plan; the bullish / bearish votes are not in the API. Used: fear and greed, free.

**Open.** Results after 30 closed test trades. Trading it through IBIT or MSTR options only
if they earn something after costs. Which accounts are worth their cost.
