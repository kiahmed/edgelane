# Open items

One list of what's left undone, by product. Collected 2026-11-24 from every EdgeLane
session since 2026-11-16 (plus the Reflex and portal sessions where they touch this repo).
**Rule:** any future work left undone goes here, under its product. Strike a line through when it ships (reviewed); delete it later.

## Matrix
- **Fly breakeven + profit-taking:** show breakevens in bright white on the engine-pick targets line, and add fly exit rules. Spec: [matrix_spec.md](matrix_spec.md), Part V.
- **OTM strike fix, live check:** strikes stay out of the money is unit-tested only (range day at deploy); confirm on the next up/down call.
- **Lookup grid IV ~100× too small:** projections come out near intrinsic; found during the level build, not fixed.
- ~~**Bias chip is wall-only on 0DTE:** score = side of spot vs the put wall × strength × reach, so it's ±45 and flips on every cross. It read "mild bullish" about 20 times in the Nov 25 AM sell-off. Replace with the combined bias (Levels Engine).~~ ✅ done 2026-12-03 (reviewed)
- ~~**Net GEX / DEX ignored on 0DTE:** they only feed the bias when DTE ≥ 1.5 (`intraday = dte < 1.5`, ported from the JSX engine). All trading is 0DTE, so add them to the 0DTE score.~~ ✅ done 2026-12-03 (reviewed)
- ~~**Provider extension retired:** it no longer sends anything (zero webhook posts, no stored profile rows), so the bias falls back to Tradier volume walls. Remove its webhook and `edgelane_provider` path; premium flow comes from the per-strike tracker (Levels Engine).~~ ✅ done 2026-12-03 (reviewed)
- **Pick-post gating (your call):** should pick posts depend only on the engine record? Low bias confidence still blocks them.
- **Open endpoints:** `/accuracy` is public and returns outcomes; `/diag/*` has no login. Gate them or accept. (`/webhook/*` removed 2026-12-03 with the provider extension.)
- **Signup E2E:** one real signup from a fresh inbox to confirm the link lands on Matrix.
- **Daily summary email:** built, 0 users opted in; verify the first real 4:15 PM send.
- **Logs:** a Torque logging change hid Matrix INFO logs in the container; restore the logger level if they're needed.
- **Flaky test:** one test fails intermittently in the full backend suite; never identified.

## Levels Engine
- ~~**Combined bias re-architecture:** a new module that leaves the parity-locked `bias_engine` functions untouched. It outputs one score, a confidence and a reason, and Matrix's chip points at it after replay tuning. Votes:~~ ✅ done 2026-12-03 (reviewed)
  - ~~the level engine's call and evidence: hold/fail, knife-through, premium building toward the next level;~~
  - ~~**per-strike premium pull/fade and skew drift**, from the tracker below;~~
  - ~~price structure: lower highs, failed pops, trend vs VWAP;~~
  - ~~net GEX regime (+ pins / − amplifies) and net DEX sign, now on 0DTE too;~~
  - ~~the wall magnet as one damped vote, with a dead band and hysteresis so it can't flip on a wall cross.~~
- ~~**Per-strike premium tracker (level-engine agent; no Torque changes):** tells whether a strike is *pulling* or *fading*. Today the level engine's `premium_build` watches one strike's raw mid (±8% dead band), which moves with price and time, not demand.~~ ✅ done 2026-12-03 (reviewed)
  - ~~**Each tick:** from the feed's chain, for strikes near spot plus every level strike, derive excess premium (ΔP − Δ·ΔS − θ·Δt), IV drift, aggressor-signed volume (last ≥ ask = buy, ≤ bid = sell) and the put/call IV skew.~~
  - ~~**One blended pull/fade score per level:** session-cumulative plus a recency-weighted part (the evidence half-life). No 5/15/30 windows, no UI timeframe picker.~~
  - ~~**Memory:** fixed-size running totals per strike only. Every tick's per-strike rows go to Postgres (`lvl_strike_ticks`, today only); on restart the totals are rebuilt from today's rows.~~
- ~~**Single writer:** the level engine holds a Postgres advisory lock, so a second replica can't write. Backend replicas and the UI only read, through the API. No DuckDB anywhere in the level engine.~~ ✅ done 2026-12-03 (reviewed)
- ~~**Self-cleaning, no cron:** at the close the engine writes the day summary (per ticker: close, nearest level, final per-level pull/fade, skew, ATM IV, net premium, levels held or broken), then deletes that day's raw strike ticks, ticks and evidence. On boot it does the same for any day it missed.~~ ✅ done 2026-12-03 (reviewed)
- ~~**Thesis lock:** once a level is reclaimed or lost and held, commit to "heading to X". Change only when the invalidation level breaks, not on an evidence wobble. Sit in wait/range at the open until the first level resolves.~~ ✅ done 2026-12-03 (reviewed)
- ~~**Level-to-level continuation:** after a target is hit, roll on to the next level in the same direction while the structure holds.~~ ✅ done 2026-12-03 (reviewed)
- ~~**Replay scorecard:** `make levels-scorecard DAYS=N` replays recorded days and grades alignment: did each call's target get reached before its invalidation, did the engine commit to the side and levels that played out, how early, and how often it flipped. Offline only; never used in same-day decisions.~~ ✅ done 2026-12-03 (reviewed)
- ~~**Tight levels = range:** when the bracketing levels are close (e.g. under ~2× `MIN_TARGET_PTS`), call range / wait instead of a direction. 2026-12-02 (pdc–yHOD 12 pts apart) drew 6 directional calls and most of the losses.~~ ✅ done 2026-12-03 (reviewed)
- ~~**Grade against the ratcheted invalidation:** a leg keeps its opening invalidation while the thesis ratchets, so a call +12.7 in favor was graded "flipped" (loss) when the raised floor broke.~~ ✅ done 2026-12-03 (reviewed)
- ~~**Label ungraded calls on the tile:** after `LAST_ENTRY` or with a target under `MIN_TARGET_PTS` a call still shows but is never graded — mark it "not graded — late / too close".~~ ✅ done 2026-12-03 (reviewed)
- ~~**Stale range structure + range lock (2026-12-08):** a 10:06 condor was reused when the range re-formed a level higher (deep ITM) and the range lock held while p(up) 0.66. Strikes now follow the call's levels; range is never locked.~~ ✅ done 2026-12-08 (reviewed)
- ~~**Systemic "up" bias on ties:** a 1/3 tie went to "up" by list order and the thesis lock froze the guess. Best guesses are never locked, ties go to range, contested releases a lock, outside the map waits for the turn.~~ ✅ done 2026-12-08 (reviewed)
- ~~**Scenario matrix + coherence checks:** 13 synthetic tapes on production settings plus `make levels-scorecard CHECK=1` on every recorded tick.~~ ✅ done 2026-12-08 (reviewed)
- **Pick churn within a call:** in an up call the pick swaps between bull call / call fly / long call every few minutes as scores cross; consider stickier picks within a call (your call).
- **Place on do-not-trade grid cards:** reviewer suggested disabling Place on grid cards rated "do not trade" (your call).
- **Config defaults vs live:** live runs `CONTEST_WINDOW_MIN=10`, `MIN_PICK_SHOWN_MIN=10`; code/example defaults are still 30 / 15.
- ~~**Nothing fetched while the engine is off:** Matrix's Tradier polling and the open page's database checks pause with the engine and resume with it.~~ ✅ done 2026-12-25 (reviewed; first live session still to confirm)
- **Levels missing → no trading:** 2026-11-27 and 2026-12-01 had no levels entered; consider an alert when the session opens with no levels.
- **Tune thresholds in replay (`make levels-scorecard`):** buffer, hold, contested, flip margin, `PICK_SWITCH_MARGIN`, `HEALTH_HYSTERESIS`, `GUESS_MARGIN`, the `PREMIUM_*` scales, combined-bias weights — all at defaults. Baseline 2026-11-27…12-03: legs 4–7, on side 41%, first call 90–169 min in; 2026-12-08 code: 11-30…12-08 legs 13–9, first call 19–84 min.
- **Phase 4, Torque level exits** (TP at next level, SL at invalidation): paused. The patch sits in a job temp dir (`~/.claude/jobs/37780452/tmp/phase4_torque_backup/`); move it somewhere durable.
- **Phase 5:** Simmer and Reflex read the levels, later.
- **Per-level-name rules:** names (Golden Gate, triggers, PM high, EMAs) and `condition_text` are placeholders in v1; per-name logic comes later.
- **Day summary for the next day:** level outcomes are stored; the logic that uses them isn't built.
- **Admin page exposure:** reachable from other containers on the Docker network; giving it its own network is optional.
- **Re-strike churn:** watch `plan.itm_restrikes` on trend days.
- **Optional LLM narration** of the manager's reasoning (e.g. LangGraph over the same tables), later.

## Data / housekeeping
- ~~**`make db-prune`:** a bare run is a dry run listing what would go plus Supabase usage against the free tier. Options: `ENGINE=legacy|levels|simmer`, `SKIP=table,…`, `DAYS=N`. The first real run (`ENGINE=legacy`) frees the ~168 MB of legacy Matrix tables.~~ ✅ done 2026-12-03 (reviewed)
- ~~**Stop dead writes:** `gex_snapshots` is written every poll and never read; drop it. Drop the empty `gex_profile_snapshots`, `edgelane_provider_display` and `news_signal_seen`. In levels mode, stop writing `bias_decisions` and `outcomes`.~~ ✅ done 2026-12-03 (reviewed)
- ~~**`matrix_daily_email_log` → Postgres:** a per-container dedupe log would send the 4:15 PM email once per replica.~~ ✅ done 2026-12-03 (reviewed)
- **DuckDB elimination (separate):** Simmer still uses ~10 DuckDB tables, so that migration is Simmer's own work. Matrix and the level engine leave DuckDB with this build.

## Simmer
- **Automatic promotion of the "confirmed move" rule — DESIGNED, NOT BUILT (owner decisions 2026-12-29):** paper-only until real money is separately approved; the bar is two blocks of 30 moves in a row; pulled back early at 10+ moves averaging −10 % or worse; every failed block asks for one more block in a row (up to four). Spec §18.35 is in review, then is built in three parts. **Open owner question:** who receives a promoted signal first (proposed: the admin's own paper account until the next block passes, then everyone). Earliest possible promotion is at 60 counted moves (5 on 2026-12-29). Still to decide later, on its own paper numbers: whether it may ever use real money.
- **Re-analyse the test signals — DUE when 30 moves have a closed test trade, or on 2027-01-29, whichever is first (owner, 2026-12-29):** the "confirmed move, no strong news" test trades (no-news test ledger + the weak-reason trial) and the other trial rules. Run `tools/path_a_relate.py` over every day since 2026-12-23 and read section 5: per move the entry, the result after fees, and the stock at +15 / +30 minutes; the bar count; which cases won and which lost (weak reason vs no reason, re-check items vs first items, time of day). The records are kept for good for this (migration `0066`: test-ledger trades, the items a test or trial looked at, and those ticker-days' minute data are no longer cleaned up after 90 days). Then repeat every 30 moves. Spec: [simmer_path_a_spec.md](simmer_path_a_spec.md) §18.31, §18.33, §18.35.
- **Readiness score — on watch until ~end of Feb 2027 (owner, 2026-12-25):** decide then whether to keep it or retire it. Until that decision it stays where it is, on the engine's local DuckDB file (`market-simmer-prod.duckdb`), and is **not** moved to Supabase — a move would be wasted work if it is retired. Only the readiness code uses that file (`simmer_watcher`, `simmer_catalysts`, `simmer_events`, `routes/simmer.py`); the overnight side does not.
  - *If kept:* move what it still reads to Supabase and delete the file — the latest score per ticker and one point per ticker per day (90 days), volatility history, each ticker's current catalyst list, the per-ticker cache, grading results. Build it memory-first (one batched write per sweep, tables read only at start) so it adds ~30 requests a day, not a row per sweep per ticker.
  - *If retired:* delete the file and the readiness code together.
  - *Cleaned once on 2026-12-25* with `make db-prune ENGINE=simmer` (backup next to it: `…duckdb.preclean-20261225`, delete after a week): all old news (39,909 rows — retired 2026-12-22, nothing reads it), catalysts older than the 30 days the score reads (15,079), scores older than 90 days (7,843). Kept as they are: volatility history, intraday volatility readings, the cache, grading results. Nothing prunes the file on a schedule (owner: not worth wiring for a file that may go) — run the same three commands again if it grows.
  - *Left in the code, unused:* the old news module's save/read functions and the `/simmer/news/{symbol}` route (reads an empty table now); the IV rank / percentile against the ticker's own history is still computed but only stands in on the first sweep after a start ([simmer_path_a_spec.md](simmer_path_a_spec.md) §18.26).
- **X account check — two small points on the people rule (review of 2026-12-28, optional):** (1) `x_verify.says_role` accepts a role at ANOTHER company when both sit in one sentence ("Founder of Foo, long $MU", "CEO at Foo, a customer of Micron Technology", "Ask the CEO of @microntech why"): let a cashtag not count, and require the company's name or account directly beside the role ("CEO of …", "… CEO"). (2) The word "product" in a label refuses "Chief Product Officer" and "Co-founder & Head of Product" (fails closed; the owner can switch the row on by hand): skip that word when the label has chief, officer or founder.
- **Commit history carries the owner's personal email (owner, 2026-12-28: "will do later"):** every commit pushed before 2026-12-28 — 287 across `main`, `facades`, `multiuser-prod-deploy`, `simmer`, plus 5 tags — has the personal address as author and committer; new commits use the GitHub noreply address. The repo is public. To change the old ones: back the repo up, rewrite author and committer on every branch and tag (every commit id changes), force-push each (the owner pushes), then re-sync every other working copy so none pushes the old history back. Do it after the close with the other sessions idle. It stops the address showing in the history; it does not un-publish it (clones, caches, and GitHub keeps old commits reachable by id until Support removes them). Alongside: switch on "Keep my email addresses private" and "Block command line pushes that expose my email" in GitHub's email settings. Image tags and notes that name old commit ids will no longer match.
- **X account check — "past" in a bio is only caught on the same line (review of 2026-12-28, optional):** `x_verify._bio_mentions` leaves out a company account named after "past / former / ex …" in the same line or sentence. Still tying: "Past:" on the line above the mention, "Past: @amd. @intel", "used to … at @intel", "left @intel in 2021". Refused though current: "Ex-Googler, now CTO @intel" (fails closed). Ideas: carry "past" over to a following part that starts with a mention; add "used to" and "left"; let "now / currently" reset it. Until then, after a re-check the rows switched on with "bio names @…" are listed for the owner.
- **Dashboard alert list — three small points from the review of `c8c3c9d` (2026-12-27; reviewed green, left as is on purpose until the owner has re-tested the fix):** (1) replies can land out of order, so a new alert, or one just acknowledged, can vanish or come back for up to 15 s — number each refresh, ignore a reply that is not the latest, and have the acknowledge step bump the number; (2) with a slow database, timer refreshes can overlap — skip a timer refresh while one is in flight (not the tab-view one); (3) the "no sound until you click this page" hint clears on any key or touch start, some of which do not unlock sound — check the browser's own flag before clearing it. Any change needs a test with replies in reverse order and goes back to the reviewer: `simmer/ui/src/lib/components/AlertFeed.svelte` is shared with the overnight alerts.
- **Repo watch — what the AI labs and the core crypto projects newly publish on GitHub (owner, 2026-12-27):** stage 1 is built and runs round the clock, **record only** (no trade, no alert): 11 organisations, checked every 30 min, each new repository scanned and given a committed verdict (stance, sentiment, materiality, affected tickers, evidence). Shown in the "Repo watch" block of the Listeners page (add / pause / remove there) and in the pane of each watched ticker a verdict names. **Open:** measure it (were we early, was the read right) before anything depends on it; the other five kinds of event (releases, new documents in a watched repository, improvement proposals, API changes, advisories); stage 2 (an alert for a strong event) and stage 3 (a trial rule in market hours) — the owner's call; a crypto price source for grading; a GitHub token (optional). Design and what is built: [simmer_path_a_spec.md](simmer_path_a_spec.md) → "Future listeners" → FL-1.
- **Other listeners to consider (owner, 2026-12-27):** Asia / Europe overnight, government rules at the source, live speech, model and app adoption, prediction markets, short-seller reports and more filing types. Ranked candidates, none designed: [simmer_path_a_spec.md](simmer_path_a_spec.md) → "Future listeners" → FL-2.
- **Related companies (suppliers, customers, rivals) — on hold (owner, 2026-12-27):** do not design or build it here yet; the who-moves-whom map may come from the owner's other projects `../ai_stack_development/arboryx.ai/` and `../ai_stack_development/catalyst-knowledge-graph/`. First find out what each already holds and how this engine would read it. Note: [simmer_path_a_spec.md](simmer_path_a_spec.md) → "Future listeners" → FL-2.
- **Retire DuckDB `simmer_published_events`:** still in `db.py`; drop it once the ledger is verified ([simmer_path_a_spec.md](simmer_path_a_spec.md) Part II → event ledger §8).
- **RelativeQs board size:** RQ returns only its top ~8 movers (LRCX missed); widen on the RQ side if you want more.
- **Overnight combiner modes:** your feedback is pending after live days (`llm_only` vs `combiner_blended`).
- **Gemini NEWS path:** out of prepaid credit (HTTP 402); billing, not code.
- **Signup E2E:** one real signup from a fresh inbox to confirm the link lands on Simmer.

## Torque
- **Webull gap:** one-trade-per-direction can't cover Webull, because its client can't read positions.
- **Your call:** should positions opened outside Torque get the extended 10% stop or the saved %? Also, an order placed 09:29 but filled 09:31 gets armed and guarded with different values.
- **Early-close end (13:15):** configured, not broker-verified; Tradier's calendar doesn't publish options extended hours.
- **Tradier $0.10 gap rule:** brackets on cheap contracts can't be re-priced, so the guardian falls back; watch the logs.
- **No subdomain / multi-user login yet:** add it to the CORS regex when its DNS is set up.
- **Max $ per Reflex contract (was per trade) — built, pending review/deploy (delete when shipped):** refuse a Reflex entry when its cost (limit × 100 × quantity) is over a cap. Default **$500**, set **per Torque user / broker account**: a new nullable column (e.g. `reflex_max_trade_usd`) on that account's settings row in `torque_sl_settings`, falling back to a global `app_config` default. A refused signal gets a clear reason ("over the $500 max per trade") and the refused alert tone. Reflex only; page orders unaffected. A make target (`make torque-ticker` or an account-level sibling) must show and update it.

## TP (`tools/tradier_positions.py`, the `tp` trade client)
- **OTOCO orders:** let `tp` manage OTOCO brackets: open one, list it with its legs, re-price a leg, cancel. Today it handles plain positions and orders only.

## Reflex touchpoints
- **Restart rule:** its CLAUDE.md says no restarts 04:00–16:00, but signal hours now run to 16:15. Update if wanted.
- **Old non-SPY posts 28 / 29 / 33:** still show `$SPY` / `#SPY`; re-rendering them is your call.
- **Pre-analysis:** confirm on the first live labelled headline, then review two weeks of results.

## Platform / auth / portal
- **One shared market calendar (proposed 2026-12-25, not built):** Matrix, Torque and Simmer each read Tradier's market calendar themselves, and Torque keeps a month at a time, so it can miss a closure announced mid-month. Proposal: the backend reads it once per weekday, saves it to the database, and every tool uses that copy (own read only if it is missing). The daily read stays whatever the level engine is doing (owner).
- **Portal auth-link fix:** pushed (`1e5ff1f`, `f1b125b`), but the live page doesn't show it yet; deploy and verify.
- **Token links in browser history:** always send auth emails with the product redirect (`make invite` / `make reset-password`), never the dashboard buttons.
- **Commit discipline:** commit or push only on the owner's word; a reviewer once pushed unasked.
- **Gitignored live config:** edits such as `HIT_TOL_PTS=5.0` aren't versioned; keep the `.example` files in sync.
